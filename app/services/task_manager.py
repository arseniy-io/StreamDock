from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import nullcontext
import re
import time
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from stat import S_ISREG
from threading import Event, RLock, Thread
from urllib.parse import urlsplit
from uuid import uuid4

from app.config import DOWNLOADS_DIR
from app.models.instagram_details import BrowserInstagramDetails, InstagramParameters
from app.models.schemas import ObservedQueueEntry, QueueEntry
from app.services.downloader import (
    DownloadCancelled,
    VideoAnalysisError,
    download_audio,
    download_video,
)
from app.services.extension_downloader import MediaDnsError, download_extension_stream, normalize_extension_stream_url
from app.services.extension_requests import (
    REQUEST_ID, AppStopping, ExtensionReceipts, RequestKind, RequestReceipt,
    RequestRejected, RequestState, SavedFile, request_fingerprint,
)
from app.services.download_checkpoint import DownloadCheckpoint
from app.services.browser_download import BrowserDownload
from app.services.instagram import canonical_instagram_url
from app.services.instagram_downloader import InstagramDownloadError, download_instagram_bundle, transcribe_saved_instagram_bundle
from app.services.instagram_state import (
    bundle_files, find_bundle, find_request_bundle, load_state, reserve_bundle, save_state, transcript_edited, verify_resume,
)
from app.services.private_logging import redact_diagnostics
from app.services.transcriber import TranscriptionError, transcribe_local_file, transcribe_video


logger = logging.getLogger(__name__)
MAX_ACTIVE_TASK_PROGRESS = 99.0


class DownloadCleanupError(Exception):
    """Cleanup could not verify that all files belonged to this request."""


def _completed_cleanup_event() -> Event:
    event = Event()
    event.set()
    return event


@dataclass
class TaskRecord:
    task_id: str
    status: str = "pending"
    stage: str = "preparing"
    progress: float | None = 0
    message: str = "Задача создана"
    error: str | None = None
    processed_seconds: float | None = None
    total_seconds: float | None = None
    eta_seconds: float | None = None
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    speed_bytes_per_second: float | None = None
    video_quality: int | None = None
    files: list[Path] = field(default_factory=list)
    output_folder: Path | None = None
    transcript_path: Path | None = None
    transcription_task_id: str | None = None
    file_roles: dict[Path, str] = field(default_factory=dict)
    bundle_id: str | None = None
    include_details: bool = False
    details_status: str = "disabled"
    warnings: list[str] = field(default_factory=list)
    preserved_paths: set[Path] = field(default_factory=set, repr=False)
    owned_files: dict[Path, tuple[int, int]] = field(default_factory=dict, repr=False)
    item_errors: list[dict[str, str]] = field(default_factory=list)
    cleanup_paths: list[Path] = field(default_factory=list, repr=False)
    cleanup_complete: Event = field(default_factory=_completed_cleanup_event, repr=False)
    cancel_event: Event = field(default_factory=Event, repr=False)
    can_resume: bool = False
    download_checkpoint: DownloadCheckpoint | None = field(default=None, repr=False)
    preserve_download: Event = field(default_factory=Event, repr=False)
    media_ready: bool = False
    media_files: list[Path] = field(default_factory=list, repr=False)
    request_id: str | None = None
    request_kind: RequestKind | None = None
    request_key: str | None = None
    publishing: bool = False
    shutdown_requested: bool = False
    request_running: bool = False
    discard_download: bool = False
    unconfirmed_output: bool = False
    queue_entry: QueueEntry | None = None

    def __post_init__(self) -> None:
        # У восстановленных задач первоначальные номера файлов уже есть в записи.
        if self.files and not self.request_id and not self.bundle_id:
            self.remember_files(self.files)

    def remember_files(self, paths: list[Path]) -> None:
        for path in paths:
            if path in self.owned_files or path.resolve() != path.absolute():
                continue
            try:
                metadata = path.stat()
            except FileNotFoundError:
                continue
            if S_ISREG(metadata.st_mode):
                self.owned_files[path.absolute()] = (metadata.st_dev, metadata.st_ino)

    def current_file_stat(self, path: Path):
        """Не открывать файл, который появился по прежнему имени после сохранения."""
        try:
            if path.resolve() != path.absolute():
                return None
            metadata = path.stat()
        except (OSError, RuntimeError):
            return None
        if not S_ISREG(metadata.st_mode):
            return None
        expected = self.owned_files.get(path.absolute())
        if expected is not None and expected != (metadata.st_dev, metadata.st_ino):
            return None
        return metadata

    def missing_result(self, roles: set[str] | None = None) -> bool:
        """История без списка файлов допустима только для ранее импортированных записей."""
        if self.status != "completed" or not self.files:
            return False
        if roles is None:
            roles = {self.file_roles.get(path, "other") for path in self.files if self.current_file_stat(path) is not None}
        return not roles or (self.request_kind is not None and "video" not in roles)


@dataclass
class QueuedDownload:
    entry: QueueEntry
    updated_at: int
    can_clear: bool
    task: TaskRecord


class TaskManager:
    def __init__(self, output_directory: Path = DOWNLOADS_DIR) -> None:
        self.output_directory = output_directory.resolve()
        self._tasks: dict[str, TaskRecord] = {}
        self._extension_request_tasks: dict[str, str] = {}
        self._browser_downloads: dict[str, BrowserDownload] = {}
        self._extension_sources: dict[str, tuple] = {}
        self._extension_stream_tasks: dict[str, str] = {}
        self._waiting_downloads: dict[str, tuple[Callable, tuple]] = {}
        self._active_download_id: str | None = None
        self._last_queued_at = 0
        self._lock = RLock()
        self._receipts = ExtensionReceipts(self.output_directory)
        self._stopping = False

    def _queue_entry(self, request_id: str | None, title: str, source_host: str = "") -> QueueEntry | None:
        if request_id is None:
            return None
        self._last_queued_at = max(self._last_queued_at + 1, time.time_ns() // 1_000_000)
        return QueueEntry(
            job_id=request_id, title=" ".join(title.split())[:260] or "Видео",
            source_host=source_host if re.fullmatch(r"[\w.-]{1,255}", source_host) else "",
            queued_at=self._last_queued_at,
        )

    def _schedule_download(self, task: TaskRecord, target: Callable, *args) -> None:
        task.stage = "queued"
        task.message = "Загрузка начнётся после предыдущих роликов"
        task.request_running = False
        self._waiting_downloads[task.task_id] = (target, args)
        self._start_next_download()

    def _start_next_download(self) -> None:
        if self._stopping or self._active_download_id is not None:
            return
        while self._waiting_downloads:
            task_id = next(iter(self._waiting_downloads))
            target, args = self._waiting_downloads.pop(task_id)
            task = self._tasks[task_id]
            self._active_download_id = task_id
            task.request_running = task.request_id is not None
            task.stage = "preparing"
            task.message = "Подключаемся к источнику видео"
            try:
                Thread(target=self._run_scheduled_download, args=(target, args), daemon=True,
                       name=f"extension-{task_id[:8]}").start()
                return
            except RuntimeError:
                logger.exception("Не удалось запустить загрузку %s", task_id)
                self._active_download_id = None
                self._close_browser_receiver(task_id)
                task.status = "failed"
                task.stage = "error"
                task.message = "Не удалось начать загрузку"
                self._end_extension_request(task)

    def _run_scheduled_download(self, target: Callable, args: tuple) -> None:
        try:
            target(*args)
        finally:
            with self._lock:
                self._active_download_id = None
                self._start_next_download()

    def _close_browser_receiver(self, task_id: str) -> None:
        receiver = self._browser_downloads.pop(task_id, None)
        if receiver is not None:
            try:
                receiver.close()
            except OSError:
                logger.exception("Не удалось закрыть временную загрузку из браузера %s", task_id)

    def _drop_waiting_download(self, task_id: str) -> None:
        if self._waiting_downloads.pop(task_id, None) is not None:
            self._close_browser_receiver(task_id)

    def _write_request(self, task: TaskRecord, state: RequestState) -> None:
        if task.request_id is None:
            return
        files = []
        if state in {"publishing", "completed", "failed", "cancelling", "cancel_failed"}:
            files = [SavedFile(path=path.relative_to(self.output_directory).as_posix(), device=device, inode=inode,
                               role=task.file_roles.get(path, "video" if not task.bundle_id else "other"))
                     for path, (device, inode) in task.owned_files.items()]
        unconfirmed = task.unconfirmed_output or (task.request_running and task.publishing and not files)
        self._receipts.write(task.request_id, RequestReceipt(
            state=state, kind=task.request_kind, fingerprint=task.request_key, bundle_id=task.bundle_id,
            files=files, unconfirmed_output=unconfirmed if state in {"cancelling", "cancel_failed"} else False,
            video_quality=task.video_quality,
            error=task.error if state == "cancel_failed" else None,
            queue_entry=task.queue_entry, queue_updated_at=time.time_ns() // 1_000_000,
        ))

    def _remember_request_result(self, task: TaskRecord) -> None:
        if task.request_id is None or task.status not in {"completed", "failed", "cancelled"}:
            return
        state = "interrupted" if task.shutdown_requested and task.status != "completed" else task.status
        if task.stage == "cancel_failed":
            state = "cancel_failed"
        try:
            self._write_request(task, state)
        except (OSError, ValueError):
            logger.exception("Не удалось сохранить результат запроса расширения %s", task.request_id)

    def _restore_request_result(self, request_id: str, receipt: RequestReceipt, *, register: bool = True) -> TaskRecord:
        files = [(path, item.role) for item in receipt.files
                 if (path := self._receipts.restore_file(item)) is not None]
        owned_files = {}
        for item in receipt.files:
            path = self.output_directory / item.path
            if path.is_relative_to(self.output_directory) and ".." not in path.parts:
                owned_files[path] = (item.device, item.inode)
        completed = receipt.state == "completed" and (receipt.kind is None or any(role == "video" for _, role in files))
        status = "completed" if completed else "cancelled" if receipt.state == "cancelled" else "failed"
        stage = "cancel_failed" if receipt.state == "cancel_failed" else "error" if status == "failed" else status
        task = TaskRecord(task_id=request_id, status=status, stage=stage,
                          progress=100 if completed else None, request_id=request_id,
                          request_kind=receipt.kind, request_key=receipt.fingerprint,
                          bundle_id=receipt.bundle_id, files=[path for path, _ in files], queue_entry=receipt.queue_entry,
                          file_roles=dict(files), owned_files=owned_files,
                          video_quality=receipt.video_quality,
                          output_folder=files[0][0].parent if files else None,
                          unconfirmed_output=receipt.unconfirmed_output or (receipt.state == "publishing" and not owned_files),
                          message={"completed": "Файлы уже сохранены", "cancelled": "Загрузка отменена",
                                   "failed": "Предыдущая загрузка не завершена"}[status])
        if status == "failed":
            task.error = receipt.error or ("Готовый файл перемещён или изменён" if receipt.state == "completed"
                                          else "Откройте источник, если хотите повторить загрузку")
        if register:
            self._tasks[task.task_id] = task
            self._extension_request_tasks[request_id] = task.task_id
        return task

    def _existing_extension_request(self, request_id: str, kind: RequestKind, key: str) -> TaskRecord | None:
        receipt = self._receipts.read(request_id)
        existing = self._tasks.get(self._extension_request_tasks.get(request_id, ""))
        if existing is None and request_id in self._tasks:
            raise RequestRejected("Этот идентификатор уже используется другой задачей")
        if receipt is not None:
            if receipt.state in {"cancelling", "cancel_failed", "cancelled"}:
                raise RequestRejected("Загрузка уже отменена")
            if receipt.kind != kind or receipt.fingerprint != key:
                raise RequestRejected("Этот идентификатор запроса уже связан с другими параметрами")
        if existing is not None:
            if existing.request_kind != kind or existing.request_key != key:
                raise RequestRejected("Этот идентификатор запроса уже связан с другими параметрами")
            return existing
        if receipt is not None:
            if receipt.state in {"completed", "failed"}:
                return self._restore_request_result(request_id, receipt)
            if receipt.state == "publishing" or kind == "browser":
                raise RequestRejected("Предыдущая загрузка прервалась. Проверьте папку downloads и откройте источник")
        return None

    def extension_request_state(self, request_id: str, *, cancel: bool = False,
                                only_unaccepted: bool = False) -> dict:
        with self._lock:
            receipt = self._receipts.read(request_id)
            if cancel and receipt and receipt.queue_hidden:
                if only_unaccepted or receipt.state == "cancelled":
                    return {"state": "cancelled"}
                raise RequestRejected("Запись уже убрана из очереди")
            task = self._tasks.get(self._extension_request_tasks.get(request_id, ""))
            if task is None and receipt and (
                receipt.state in {"completed", "failed", "cancel_failed"}
                or (cancel and not only_unaccepted and receipt.state != "cancelled")
            ):
                task = self._restore_request_result(request_id, receipt)
            never_started_here = task is None and (receipt is None or receipt.state in {"active", "interrupted"})
            if cancel:
                if task is None and (receipt is None or (only_unaccepted and never_started_here)):
                    self._receipts.write(request_id, RequestReceipt(state="cancelled"))
                    return {"state": "cancelled"}
                if task is not None and not only_unaccepted:
                    self._request_extension_cancellation(task)
            if task is not None:
                if task.stage == "cancelling" and task.discard_download:
                    return {"state": "cancelling", "task_id": task.task_id}
                if task.stage == "cancel_failed":
                    return {"state": "cancel_failed", "task_id": task.task_id, "error": task.error}
                if task.shutdown_requested and task.status in {"failed", "cancelled"}:
                    return {"state": "interrupted", "recoverable": task.request_kind != "browser"}
                if task.missing_result():
                    return {"state": "failed", "task_id": task.task_id}
                state = "active" if task.status in {"pending", "running"} else task.status
                return {"state": state, "task_id": task.task_id}
            if receipt is None:
                return {"state": "missing"}
            if receipt.state in {"cancelling", "cancelled"}:
                return {"state": receipt.state}
            return {"state": "interrupted", "recoverable": receipt.kind != "browser" and receipt.state != "publishing"}

    def observe_download_queue(self, entries: list[ObservedQueueEntry]) -> list[str]:
        """Добавляет к старым записям только данные, которые нужны списку."""
        with self._lock:
            known = self._receipts.queue()
            removed = []
            for observed in entries:
                job_id = observed.job_id
                try:
                    receipt = known.get(job_id) or self._receipts.read(job_id)
                    if receipt and receipt.queue_hidden:
                        removed.append(job_id)
                        continue
                    if receipt and receipt.queue_entry:
                        continue
                    if receipt is None:
                        if not observed.finished:
                            continue
                        receipt = RequestReceipt(state=observed.finished)
                    entry = QueueEntry(**observed.model_dump(exclude={"finished"}))
                    self._receipts.write(job_id, receipt.model_copy(update={
                        "queue_entry": entry, "queue_updated_at": entry.queued_at,
                    }))
                    task = self._tasks.get(self._extension_request_tasks.get(job_id, ""))
                    if task is not None:
                        task.queue_entry = entry
                except (OSError, ValueError):
                    logger.warning("Не удалось связать старую запись очереди %s", job_id, exc_info=True)
            return removed

    def _can_clear_download(self, task: TaskRecord | None) -> bool:
        return task is None or (
            task.task_id != self._active_download_id
            and task.stage != "cancelling"
            and (task.task_id in self._waiting_downloads or task.status not in {"pending", "running"})
        )

    def download_queue(self) -> list[QueuedDownload]:
        with self._lock:
            result = []
            for job_id, receipt in self._receipts.queue().items():
                if receipt.queue_hidden:
                    continue
                task = self._tasks.get(self._extension_request_tasks.get(job_id, ""))
                snapshot = task or self._restore_request_result(job_id, receipt, register=False)
                if task is None and receipt.state in {"active", "interrupted", "publishing"}:
                    snapshot.shutdown_requested = True
                    snapshot.message = "Загрузка прервана"
                result.append(QueuedDownload(
                    receipt.queue_entry, receipt.queue_updated_at, self._can_clear_download(task),
                    snapshot,
                ))
            return sorted(result, key=lambda item: (
                item.task.status not in {"pending", "running"},
                item.can_clear,
                item.entry.queued_at if item.task.status in {"pending", "running"} else -item.updated_at,
            ))

    def clear_download_queue(self, job_id: str | None = None) -> dict:
        removed, kept_active, errors = [], [], {}
        with self._lock:
            entries = sorted(self._receipts.queue().items(), key=lambda item: item[0] not in self._waiting_downloads)
            for request_id, receipt in entries:
                if receipt.queue_hidden or (job_id is not None and job_id != request_id):
                    continue
                task = self._tasks.get(self._extension_request_tasks.get(request_id, ""))
                if not self._can_clear_download(task):
                    kept_active.append(request_id)
                    continue
                try:
                    if receipt.kind == "stream" and receipt.state != "completed" and receipt.fingerprint:
                        partial = task or self._restore_request_result(request_id, receipt, register=False)
                        if partial.download_checkpoint is None:
                            partial.download_checkpoint = DownloadCheckpoint(self.output_directory, saved_key=receipt.fingerprint)
                        self._discard_request_checkpoint(partial, include_hidden_owner=True)
                    self._receipts.write(request_id, receipt.model_copy(update={
                        "queue_hidden": True, "state": "completed" if receipt.state == "completed" else "cancelled",
                    }))
                except (OSError, ValueError, DownloadCleanupError):
                    logger.warning("Не удалось очистить запись очереди %s", request_id, exc_info=True)
                    errors[request_id] = "Не удалось удалить сохранённые части. Повторите очистку"
                    continue
                if task is not None:
                    self._drop_waiting_download(task.task_id)
                    self._tasks.pop(task.task_id, None)
                    self._extension_sources.pop(task.task_id, None)
                    if self._extension_stream_tasks.get(task.request_key) == task.task_id:
                        self._extension_stream_tasks.pop(task.request_key, None)
                self._extension_request_tasks.pop(request_id, None)
                removed.append(request_id)
        return {"removed": removed, "kept_active": kept_active, "errors": errors}

    def create_video_download(
        self,
        url: str,
        height: int,
        *,
        start_seconds: float | None = None,
        end_seconds: float | None = None,
    ) -> TaskRecord:
        task = TaskRecord(task_id=str(uuid4()))
        with self._lock:
            self._tasks[task.task_id] = task
        thread = Thread(
            target=self._run_video_download,
            args=(task.task_id, url, height, start_seconds, end_seconds),
            daemon=True,
            name=f"download-{task.task_id[:8]}",
        )
        thread.start()
        return task

    def create_audio_download(
        self,
        url: str,
        *,
        output_format: str,
        bitrate_kbps: int,
        start_seconds: float | None = None,
        end_seconds: float | None = None,
    ) -> TaskRecord:
        task = TaskRecord(task_id=str(uuid4()), message="Загрузка аудио добавлена в очередь")
        with self._lock:
            self._tasks[task.task_id] = task
        thread = Thread(
            target=self._run_audio_download,
            args=(task.task_id, url, output_format, bitrate_kbps, start_seconds, end_seconds),
            daemon=True,
            name=f"audio-{task.task_id[:8]}",
        )
        thread.start()
        return task

    def create_extension_download(
        self,
        stream_url: str,
        *,
        title: str,
        stream_kind: str,
        request_headers: dict[str, str],
        client_request_id: str | None = None,
        include_transcription: bool = False,
        instagram_media_url: str | None = None,
        instagram_options: dict | None = None,
        include_details: bool = False,
        browser_details: BrowserInstagramDetails | None = None,
    ) -> TaskRecord:
        with self._lock:
            instagram_url = canonical_instagram_url(stream_url)
            options = dict(instagram_options or {})
            checkpoint = None
            if instagram_url:
                parameters = InstagramParameters(include_details=include_details, include_transcription=include_transcription,
                                                 **options)
                request_kind = "instagram"
                request_key = request_fingerprint(instagram_url, parameters.model_dump(mode="json"))
            else:
                checkpoint = DownloadCheckpoint(self.output_directory, normalize_extension_stream_url(stream_url))
                request_kind = "stream"
                request_key = checkpoint.key
            if client_request_id:
                existing_task = self._existing_extension_request(client_request_id, request_kind, request_key)
                if existing_task is not None:
                    return existing_task
            if self._stopping:
                raise AppStopping()

            if checkpoint is not None:
                previous = self._tasks.get(self._extension_stream_tasks.get(checkpoint.key, ""))
                if previous is not None and previous.status in {"pending", "running"}:
                    raise RequestRejected("Этот поток уже скачивается. Откройте его текущую задачу")

            task = TaskRecord(task_id=client_request_id or str(uuid4()), message="Видеопоток добавлен в очередь",
                              download_checkpoint=checkpoint, request_id=client_request_id,
                              request_kind=request_kind, request_key=request_key,
                              queue_entry=self._queue_entry(client_request_id, title, urlsplit(stream_url).hostname or ""))
            if instagram_url:
                recovered = find_request_bundle(self.output_directory, client_request_id) if client_request_id else None
                if recovered is not None:
                    folder, state = recovered
                    if state.canonical_url != instagram_url or state.parameters != parameters:
                        raise RequestRejected("Этот идентификатор запроса уже связан с другими параметрами")
                    verify_resume(folder, state)
                    task.preserved_paths = {path.resolve() for path in folder.iterdir() if path.is_file()}
                else:
                    folder, state = reserve_bundle(self.output_directory, stream_url, parameters, client_request_id=client_request_id)
                task.output_folder = folder
                task.bundle_id = state.bundle_id
                task.include_details = include_details
                task.details_status = state.details_status
                options.update(include_details=include_details, bundle_id=state.bundle_id, browser_details=browser_details)
            self._write_request(task, "active")
            self._tasks[task.task_id] = task
            if checkpoint is not None:
                self._extension_stream_tasks[checkpoint.key] = task.task_id
                if previous is not None and previous.can_resume:
                    previous.can_resume = False
                    self._extension_sources.pop(previous.task_id, None)
                self._extension_sources[task.task_id] = (
                    stream_url, title, stream_kind, dict(request_headers), include_transcription,
                    instagram_media_url, options,
                )
            if client_request_id:
                self._extension_request_tasks[client_request_id] = task.task_id
            self._schedule_download(
                task, self._run_extension_download, task.task_id, stream_url, title, stream_kind, dict(request_headers),
                include_transcription, instagram_media_url, options,
            )
        return task

    def resume_extension_download(self, task_id: str) -> TaskRecord:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            if task.download_checkpoint is None:
                raise ValueError("Эта задача не поддерживает продолжение загрузки потока")
            if task.status in {"pending", "running", "completed"}:
                return task
            if task.request_running:
                raise ValueError("Дождитесь завершения предыдущей попытки")
            if task.status != "failed" or not task.can_resume or task_id not in self._extension_sources:
                raise ValueError("Для продолжения откройте страницу с видео и выберите тот же поток")
            if self._stopping:
                raise AppStopping()
            if self._extension_stream_tasks.get(task.download_checkpoint.key) != task_id:
                raise ValueError("Этот поток уже продолжен другой загрузкой")
            if task.queue_entry:
                task.queue_entry = self._queue_entry(task.request_id, task.queue_entry.title, task.queue_entry.source_host)
            self._write_request(task, "active")
            task.publishing = False
            task.shutdown_requested = False
            task.cancel_event.clear()
            task.preserve_download.clear()
            task.status = "pending"
            task.error = None
            task.can_resume = False
            task.speed_bytes_per_second = task.eta_seconds = None
            self._schedule_download(task, self._run_extension_download, task_id, *self._extension_sources[task_id])
            return task

    def resume_instagram_bundle(self, bundle_id: str, *, request_headers=None, media_url=None, browser_details=None) -> TaskRecord:
        with self._lock:
            if any(task.bundle_id == bundle_id and task.status in {"pending", "running"} for task in self._tasks.values()):
                raise ValueError("Эта сборка уже обрабатывается")
            folder, state = find_bundle(self.output_directory, bundle_id)
            verify_resume(folder, state)
            if state.stages.get("local_transcription") in {"pending", "failed"}:
                options = state.language_detection.get("transcription_options")
                video = next((folder / item.name for item in state.files if item.role == "video"), None)
                if isinstance(options, dict) and video is not None:
                    return self.create_file_transcription(video, video.name, bundle_id=bundle_id, **options)
            task = TaskRecord(task_id=str(uuid4()), bundle_id=bundle_id, output_folder=folder,
                              include_details=state.parameters.include_details, details_status=state.details_status,
                              message="Возобновляем сохранённую сборку")
            task.preserved_paths = {path.resolve() for path in folder.iterdir() if path.is_file()}
            self._tasks[task.task_id] = task
            options = state.parameters.model_dump()
            include_transcription = options.pop("include_transcription")
            options.update(bundle_id=bundle_id, browser_details=browser_details)
        Thread(target=self._run_extension_download,
               args=(task.task_id, state.canonical_url, "Ролик Instagram", "video", dict(request_headers or {}),
                     include_transcription, media_url, options), daemon=True, name=f"instagram-resume-{task.task_id[:8]}").start()
        return task

    @staticmethod
    def _set_transcript_files(task: TaskRecord, paths: list[Path]) -> None:
        task.remember_files(paths)
        task.files = paths
        task.file_roles = {path: "transcript" for path in paths}
        task.transcript_path = next((path for path in paths if path.suffix.lower() == ".md"), None)

    def _finish_transcription(self, task: TaskRecord, files: list[Path], message: str) -> None:
        with self._lock:
            if task.bundle_id:
                task.files = files
                self._hydrate_bundle(task)
                task.transcript_path = next((path for path in reversed(files) if path.suffix == ".md"
                                             and task.file_roles.get(path.resolve()) == "transcript"), None)
                message = "Транскрибация сохранена в исходной папке ролика"
            else:
                self._set_transcript_files(task, files)
            if not task.cancel_event.is_set():
                task.status = task.stage = "completed"
                task.progress = 100
                task.message = message
                return
            self._prepare_cancelled_output_cleanup(task, files)
        self._run_cancelled_output_cleanup(task.task_id, files)

    def replace_transcript(self, task: TaskRecord, path: Path, temporary: Path) -> None:
        """После сохранения редактором новый файл остаётся связан с задачей."""
        with self._lock:
            if (task.status != "completed" or task.transcript_path != path
                    or task.current_file_stat(path) is None):
                raise ValueError("Исходный файл изменился. Откройте транскрибацию заново")
            stat = temporary.stat()
            temporary.replace(path)
            task.owned_files[path] = (stat.st_dev, stat.st_ino)
            if task.bundle_id:
                transcript_edited(path.parent, path)
                self._hydrate_bundle(task)
                task.transcript_path = path
            self._remember_request_result(task)

    @staticmethod
    def _hydrate_bundle(task: TaskRecord) -> None:
        if task.output_folder is None or not (task.output_folder / "Состояние.md").is_file():
            return
        state = load_state(task.output_folder)
        task.bundle_id = state.bundle_id
        task.details_status = state.details_status
        task.warnings = list(state.warnings)
        task.file_roles = {(task.output_folder / item.name).resolve(): item.role for item in state.files}
        task.file_roles[(task.output_folder / "Состояние.md").resolve()] = "state"
        task.transcript_path = next((path for path, role in task.file_roles.items()
                                    if role == "transcript" and path.suffix.lower() == ".md" and path.is_file()), None)
        registered = [task.output_folder / item.name for item in state.files] + [task.output_folder / "Состояние.md"]
        for path in registered if task.request_id else task.files:
            if task.request_id and path.resolve() != path:
                continue
            if (task.request_id or path.resolve() not in task.preserved_paths) and path.is_file():
                stat = path.stat()
                resolved = path.resolve()
                identity = (stat.st_dev, stat.st_ino)
                if task.request_id and task.file_roles.get(resolved) not in {"state", "metadata"}:
                    task.owned_files.setdefault(resolved, identity)
                else:
                    task.owned_files[resolved] = identity

    def create_browser_download(self, filename: str, total: int, mime_type: str, client_request_id: str) -> TaskRecord:
        with self._lock:
            request_key = request_fingerprint(filename, total, mime_type)
            existing = self._existing_extension_request(client_request_id, "browser", request_key)
            if existing is not None:
                return existing
            if self._stopping:
                raise AppStopping()
            receiver = BrowserDownload(filename, total, mime_type)
            task = TaskRecord(task_id=client_request_id, message="Подключаемся к вкладке Telegram",
                              downloaded_bytes=0, total_bytes=total, request_id=client_request_id,
                              request_kind="browser", request_key=request_key,
                              queue_entry=self._queue_entry(client_request_id, filename, "web.telegram.org"))
            try:
                self._write_request(task, "active")
            except (OSError, ValueError):
                receiver.close()
                raise
            self._tasks[task.task_id] = task
            self._extension_request_tasks[client_request_id] = task.task_id
            self._browser_downloads[task.task_id] = receiver
            self._schedule_download(task, self._run_browser_download, task, receiver)
        return task

    def browser_download(self, task_id: str) -> BrowserDownload | None:
        with self._lock:
            return self._browser_downloads.get(task_id) if task_id not in self._waiting_downloads else None

    def _run_browser_download(self, task: TaskRecord, receiver: BrowserDownload) -> None:
        try:
            path = receiver.receive(self.output_directory,
                                    lambda stage, progress, message, details=None: self._update(
                                        task.task_id, stage, progress, message, details), task.cancel_event,
                                    file_callback=lambda path: self._record_extension_output(task, path))
            self._finish_download(task, path, "Видео из Telegram сохранено")
        except DownloadCancelled:
            with self._lock:
                if not task.discard_download:
                    self._mark_cancelled(task)
        except Exception as exc:
            logger.exception("Ошибка загрузки из браузера %s", task.task_id)
            with self._lock:
                if not task.discard_download:
                    task.status = "failed"
                    task.stage = "error"
                    task.error = str(exc) if isinstance(exc, VideoAnalysisError) else "Не удалось сохранить видео. Проверьте свободное место и повторите загрузку"
                    task.message = "Не удалось скачать видео из Telegram"
        finally:
            with self._lock:
                self._browser_downloads.pop(task.task_id, None)
            self._end_extension_request(task)

    def create_transcription(
        self,
        url: str,
        *,
        engine: str = "whisper",
        model_name: str,
        language: str,
        formats: tuple[str, ...],
        include_timestamps: bool,
        paragraphize: bool,
        remove_short_fragments: bool,
        text_source: str = "auto",
        custom_terms: tuple[str, ...] = (),
        diarize_speakers: bool = False,
        speaker_count: int | None = None,
        start_seconds: float | None = None,
        end_seconds: float | None = None,
    ) -> TaskRecord:
        task = TaskRecord(task_id=str(uuid4()), message="Транскрибация добавлена в очередь")
        with self._lock:
            self._tasks[task.task_id] = task
        thread = Thread(
            target=self._run_transcription,
            args=(
                task.task_id,
                url,
                engine,
                model_name,
                language,
                formats,
                include_timestamps,
                paragraphize,
                remove_short_fragments,
                text_source,
                custom_terms,
                diarize_speakers,
                speaker_count,
                start_seconds,
                end_seconds,
            ),
            daemon=True,
            name=f"transcription-{task.task_id[:8]}",
        )
        thread.start()
        return task

    def transcribe_download(self, task_id: str) -> TaskRecord:
        """Передаёт сохранённое видео локальному распознаванию без повторной загрузки."""
        with self._lock:
            if self._stopping:
                raise AppStopping()
            source = self.get(task_id)
            if source is None or not source.request_id:
                raise KeyError(task_id)
            videos = [path for path in source.files if source.file_roles.get(path) == "video"]
            if source.status != "completed" or len(videos) != 1 or source.discard_download:
                raise ValueError("Для транскрибации нужна завершённая загрузка с одним видео")
            video = videos[0]
            saved = self._receipts.file(video, "video")
            if not video.is_file() or source.owned_files.get(video) != (saved.device, saved.inode):
                raise ValueError("Исходное видео перемещено или заменено")
            previous = self._tasks.get(source.transcription_task_id or "")
            if previous and (previous.status in {"pending", "running"} or (
                previous.status == "completed" and previous.files
                and all(previous.current_file_stat(path) is not None for path in previous.files)
            )):
                return previous
            task = self.create_file_transcription(
                video, video.name, engine="hybrid", model_name="large-v3", language="ru",
                formats=("md", "txt"), include_timestamps=True, paragraphize=True,
                remove_short_fragments=False, bundle_id=source.bundle_id,
            )
            source.transcription_task_id = task.task_id
            return task

    def create_file_transcription(
        self,
        source_path: Path,
        original_name: str,
        *,
        engine: str = "whisper",
        model_name: str,
        language: str,
        formats: tuple[str, ...],
        include_timestamps: bool,
        paragraphize: bool,
        remove_short_fragments: bool,
        custom_terms: tuple[str, ...] = (),
        diarize_speakers: bool = False,
        speaker_count: int | None = None,
        bundle_id: str | None = None,
        temporary_upload: bool = False,
    ) -> TaskRecord:
        task = TaskRecord(task_id=str(uuid4()), message="Локальный файл добавлен в очередь")
        upload_identity = None
        if temporary_upload:
            root = Path(tempfile.gettempdir()).resolve()
            if (source_path.resolve() != source_path.absolute() or source_path.parent == root
                    or not source_path.is_relative_to(root) or source_path.is_relative_to(self.output_directory)):
                raise ValueError("Не удалось подтвердить временную копию медиафайла")
            stat = source_path.stat()
            upload_identity = (stat.st_dev, stat.st_ino)
        with self._lock:
            if bundle_id is not None:
                if any(item.bundle_id == bundle_id and item.status in {"pending", "running"} for item in self._tasks.values()):
                    raise ValueError("Этот ролик уже обрабатывается. Дождитесь завершения текущей операции")
                folder, state = find_bundle(self.output_directory, bundle_id)
                verify_resume(folder, state)
                task.bundle_id, task.output_folder = bundle_id, folder
                task.files = bundle_files(folder, state)
                task.media_ready = True
                task.media_files = list(task.files)
                task.preserved_paths = {path.resolve() for path in folder.iterdir() if path.is_file()}
                self._hydrate_bundle(task)
            self._tasks[task.task_id] = task
        thread = Thread(
            target=self._run_file_transcription,
            args=(
                task.task_id,
                source_path.resolve(),
                original_name,
                engine,
                model_name,
                language,
                formats,
                include_timestamps,
                paragraphize,
                remove_short_fragments,
                custom_terms,
                diarize_speakers,
                speaker_count,
                upload_identity,
            ),
            daemon=True,
            name=f"file-transcription-{task.task_id[:8]}",
        )
        try:
            thread.start()
        except RuntimeError:
            with self._lock:
                self._tasks.pop(task.task_id, None)
            raise
        return task

    def create_queue_task(
        self,
        items: tuple[dict[str, str | None], ...],
        *,
        action: str,
        height: int,
        output_format: str,
        bitrate_kbps: int,
        engine: str,
        model_name: str,
        language: str,
        formats: tuple[str, ...],
        include_timestamps: bool,
        paragraphize: bool,
        remove_short_fragments: bool,
        text_source: str,
        custom_terms: tuple[str, ...],
        diarize_speakers: bool = False,
        speaker_count: int | None = None,
    ) -> TaskRecord:
        if not items or len(items) > 50:
            raise ValueError("Очередь должна содержать от 1 до 50 элементов")
        if action not in {"transcription", "video", "audio"}:
            raise ValueError("Неизвестное действие для очереди")

        task = TaskRecord(task_id=str(uuid4()), message="Очередь добавлена в обработку")
        with self._lock:
            self._tasks[task.task_id] = task
        thread = Thread(
            target=self._run_queue_task,
            args=(
                task.task_id,
                items,
                action,
                height,
                output_format,
                bitrate_kbps,
                engine,
                model_name,
                language,
                formats,
                include_timestamps,
                paragraphize,
                remove_short_fragments,
                text_source,
                custom_terms,
                diarize_speakers,
                speaker_count,
            ),
            daemon=True,
            name=f"queue-{task.task_id[:8]}",
        )
        thread.start()
        return task

    def get(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is not None or not re.fullmatch(REQUEST_ID, task_id):
                return task
            try:
                receipt = self._receipts.read(task_id)
            except (OSError, ValueError):
                return None
            if receipt and receipt.state in {"completed", "failed", "cancel_failed"}:
                return self._restore_request_result(task_id, receipt)
            return None

    def get_extension_request_task(self, client_request_id: str | None, *, stream_url: str | None = None) -> TaskRecord | None:
        with self._lock:
            if client_request_id and stream_url is not None:
                key = DownloadCheckpoint(self.output_directory, normalize_extension_stream_url(stream_url)).key
                return self._existing_extension_request(client_request_id, "stream", key)
            return self._tasks.get(self._extension_request_tasks.get(client_request_id or "", ""))

    def active_tasks(self) -> list[TaskRecord]:
        with self._lock:
            return [task for task in self._tasks.values() if task.status in {"pending", "running"}]

    @staticmethod
    def _mark_cancelled(task: TaskRecord) -> None:
        task.status = "cancelled"
        task.stage = "cancelled"
        task.progress = None
        task.message = "Загрузка отменена. Временные файлы удалены"
        task.error = None
        task.can_resume = False
        task.processed_seconds = None
        task.total_seconds = None
        task.eta_seconds = None
        task.downloaded_bytes = None
        task.total_bytes = None
        task.speed_bytes_per_second = None
        task.files = []
        task.transcript_path = None
        task.file_roles = {}
        task.cleanup_paths = []
        task.cleanup_complete.set()

    def _remove_output_files(
        self,
        paths: list[Path],
        *,
        retry_until_removed: bool = False,
        deadline_seconds: float | None = None,
        identities: dict[Path, tuple[int, int]],
    ) -> bool:
        deadline = time.monotonic() + deadline_seconds if deadline_seconds is not None else None
        all_removed = True
        for raw_path in paths:
            try:
                path = raw_path.resolve()
            except (OSError, RuntimeError):
                logger.exception("Не удалось определить путь отменённого файла %s", raw_path)
                all_removed = False
                continue
            if path != raw_path.absolute():
                continue
            if not path.is_relative_to(self.output_directory):
                logger.error("Отказ от удаления файла вне downloads: %s", path)
                all_removed = False
                continue

            attempt = 0
            while True:
                try:
                    stat = path.lstat()
                    if not S_ISREG(stat.st_mode) or identities.get(path) != (stat.st_dev, stat.st_ino):
                        break
                    path.unlink(missing_ok=True)
                    break
                except FileNotFoundError:
                    break
                except OSError:
                    attempt += 1
                    if (deadline is not None and time.monotonic() >= deadline) or (not retry_until_removed and attempt >= 30):
                        logger.exception("Не удалось удалить отменённый файл %s", path)
                        all_removed = False
                        break
                    time.sleep(0.1 if attempt < 30 else 0.5)
        return all_removed

    def _prepare_cancelled_output_cleanup(self, task: TaskRecord, paths: list[Path]) -> None:
        task.status = "running"
        task.stage = "cancelling"
        task.progress = None
        task.message = "Удаляем загруженные данные..."
        task.files = list(paths)
        task.cleanup_paths = list(paths)
        task.cleanup_complete.clear()

    def _run_cancelled_output_cleanup(self, task_id: str, paths: list[Path]) -> None:
        task = self._tasks.get(task_id)
        if task is None:
            return
        if task.bundle_id:
            paths = [path for path in paths if path.resolve() not in task.preserved_paths]
        removed = self._remove_output_files(paths, retry_until_removed=True, deadline_seconds=30, identities=task.owned_files)
        if task.bundle_id:
            if removed and task.preserved_paths and task.output_folder and (task.output_folder / "Состояние.md").is_file():
                try:
                    state = load_state(task.output_folder)
                    state.files = [item for item in state.files if (task.output_folder / item.name).is_file()]
                    state.stages.update(attempt="cancelled", bundle="partial")
                    if not any(item.role == "transcript" for item in state.files):
                        state.stages["transcript"] = "pending"
                    save_state(task.output_folder, state)
                except Exception:
                    logger.exception("Не удалось обновить состояние отменённой попытки")
                    removed = False
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return
            if removed:
                self._remove_empty_task_folder(task)
                self._mark_cancelled(task)
                return
            task.status = "failed"
            task.stage = "error"
            task.error = "Не удалось безопасно удалить все файлы отменённой попытки"
            task.message = "Очистка отменённой загрузки не завершена"
            task.cleanup_complete.set()

    def _finish_download(self, task: TaskRecord, path: Path, message: str, *, role: str = "video") -> None:
        with self._lock:
            if task.request_id and path not in task.owned_files:
                self._record_extension_output(task, path)
            elif not task.request_id:
                task.remember_files([path])
            if task.discard_download:
                return
            if not task.cancel_event.is_set():
                task.status = "completed"
                task.stage = "completed"
                task.progress = 100
                task.message = message
                task.files = [path]
                task.file_roles = {path: role}
                return
            self._prepare_cancelled_output_cleanup(task, [path])

        self._run_cancelled_output_cleanup(task.task_id, [path])

    def _record_extension_output(self, task: TaskRecord, path: Path) -> None:
        with self._lock:
            item = self._receipts.file(path, "video")
            task.owned_files[self.output_directory / item.path] = (item.device, item.inode)
            self._write_request(task, "cancelling" if task.discard_download else "publishing")

    def _request_extension_cancellation(self, task: TaskRecord) -> None:
        if task.discard_download and (task.stage == "cancelling" or task.status == "cancelled"):
            return
        if task.status == "cancelled" and not (task.files or task.owned_files):
            return
        if task.download_checkpoint is None and task.request_kind == "stream" and task.request_key:
            task.download_checkpoint = DownloadCheckpoint(self.output_directory, saved_key=task.request_key)
        self._write_request(task, "cancelling")
        self._drop_waiting_download(task.task_id)
        task.discard_download = True
        task.shutdown_requested = False
        task.preserve_download.clear()
        task.cancel_event.set()
        task.can_resume = False
        self._prepare_cancelled_output_cleanup(task, task.files)
        task.files = []
        task.media_ready = False
        task.error = None
        if not task.request_running:
            Thread(target=self._run_extension_cancellation, args=(task,), daemon=True,
                   name=f"extension-cleanup-{task.task_id[:8]}").start()

    def _end_extension_request(self, task: TaskRecord) -> None:
        with self._lock:
            discard = task.discard_download
            if not discard:
                self._remember_request_result(task)
                if task.status in {"completed", "cancelled"} or (task.status == "failed" and not task.can_resume):
                    self._extension_sources.pop(task.task_id, None)
            task.request_running = False
        if discard:
            self._run_extension_cancellation(task, collect_bundle=True)

    def _discard_request_checkpoint(self, task: TaskRecord, *, include_hidden_owner: bool = False) -> None:
        checkpoint = task.download_checkpoint
        if checkpoint is None or not checkpoint.directory.exists():
            return
        with self._lock:
            current_id = self._extension_stream_tasks.get(checkpoint.key)
        if current_id not in (None, task.task_id):
            return
        with checkpoint.acquire(create_media=False):
            owner = checkpoint.owner()
            previous = None
            if include_hidden_owner and owner and owner != task.task_id and re.fullmatch(REQUEST_ID, owner):
                previous = self._receipts.read(owner)
            if owner == task.task_id or (
                previous and previous.queue_hidden and previous.state == "cancelled" and previous.fingerprint == checkpoint.key
            ):
                checkpoint.discard()
            elif owner is None and checkpoint.has_data():
                raise DownloadCleanupError("Не удалось подтвердить, какой задаче принадлежат старые части видео")

    def _run_extension_cancellation(self, task: TaskRecord, *, collect_bundle: bool = False) -> None:
        error = None
        try:
            with self._lock:
                if task.bundle_id and any(
                    other is not task and other.bundle_id == task.bundle_id and other.status in {"pending", "running"}
                    for other in self._tasks.values()
                ):
                    raise DownloadCleanupError("Ролик открыт в другой задаче. Дождитесь её завершения и повторите отмену")
            if task.request_kind == "instagram" and task.bundle_id and (collect_bundle or not task.owned_files):
                try:
                    folder, state = find_bundle(self.output_directory, task.bundle_id)
                except FileNotFoundError:
                    pass
                else:
                    if state.client_request_id != task.request_id:
                        raise ValueError("Комплект относится к другой загрузке")
                    with self._lock:
                        task.output_folder = folder
                        task.files = bundle_files(folder, state)
                        self._hydrate_bundle(task)
            with self._lock:
                task.files = []
                task.cleanup_paths = list(task.owned_files)
                self._write_request(task, "cancelling")
            removed = self._remove_output_files(list(task.owned_files), retry_until_removed=True,
                                                deadline_seconds=30, identities=task.owned_files)
            self._discard_request_checkpoint(task)
            if task.unconfirmed_output:
                error = "Проверьте папку загрузок. Приложение закрылось во время сохранения файла"
            elif not removed:
                error = "Закройте программы, в которых открыт файл, и повторите отмену"
        except DownloadCleanupError as exc:
            error = str(exc)
        except Exception:
            logger.exception("Не удалось очистить отменённую загрузку %s", task.task_id)
            error = "Не удалось проверить или удалить все данные. Проверьте папку загрузок и повторите отмену"

        with self._lock:
            self._extension_sources.pop(task.task_id, None)
            if error is None:
                if task.bundle_id:
                    self._remove_empty_task_folder(task)
                task.output_folder = None
                task.media_ready = False
                task.media_files = []
                task.owned_files.clear()
                self._mark_cancelled(task)
                task.message = "Загрузка отменена. Скачанные файлы удалены"
            else:
                task.status = "failed"
                task.stage = "cancel_failed"
                task.message = "Отмена не завершена"
                task.error = error
                task.cleanup_complete.set()
            self._remember_request_result(task)

    def cancel(self, task_id: str) -> TaskRecord | None:
        completed_files: list[Path] | None = None
        discard_partial = False
        with self._lock:
            task = self._tasks.get(task_id)
            if task and task.discard_download:
                return task
            if task and (task_id in self._waiting_downloads or (task.request_id and task.status == "completed")):
                self._request_extension_cancellation(task)
                return task
            if task is not None:
                task.preserve_download.clear()
            if task and task.status in {"pending", "running"}:
                task.cancel_event.set()
                task.stage = "cancelling"
                task.progress = None
                task.message = "Останавливаем загрузку и удаляем временные файлы..."
            elif task and task.status == "completed":
                task.cancel_event.set()
                completed_files = list(task.files)
                self._prepare_cancelled_output_cleanup(task, completed_files)
            elif task and task.status == "failed" and task.download_checkpoint is not None:
                task.cancel_event.set()
                task.can_resume = False
                task.status = "running"
                task.stage = "cancelling"
                task.message = "Удаляем сохранённые части видео..."
                discard_partial = True

        if task and discard_partial:
            Thread(target=self._discard_extension_download, args=(task,), daemon=True,
                   name=f"partial-cleanup-{task.task_id[:8]}").start()
        if task and completed_files is not None:
            Thread(
                target=self._run_cancelled_output_cleanup,
                args=(task.task_id, completed_files),
                daemon=True,
                name=f"cancel-cleanup-{task.task_id[:8]}",
            ).start()
        return task

    def _discard_extension_download(self, task: TaskRecord) -> None:
        try:
            with self._lock:
                if self._extension_stream_tasks.get(task.download_checkpoint.key) == task.task_id:
                    with task.download_checkpoint.acquire():
                        task.download_checkpoint.discard()
                self._extension_sources.pop(task.task_id, None)
                self._mark_cancelled(task)
        except (OSError, ValueError):
            logger.exception("Не удалось удалить сохранённые части %s", task.task_id)
            with self._lock:
                task.status = "failed"
                task.stage = "error"
                task.error = "Не удалось удалить сохранённые части. Повторите отмену загрузки"
        finally:
            with self._lock:
                self._remember_request_result(task)

    def remove_terminal(self, task_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return False
            if (
                task.status not in {"completed", "failed", "cancelled"}
                or not task.cleanup_complete.is_set()
                or task.cleanup_paths
            ):
                raise ValueError("Нельзя удалить незавершённую задачу")
            files = list(task.files)
            if task.bundle_id and task.preserved_paths:
                files = [path for path in files if path.resolve() not in task.preserved_paths]

        if not self._remove_output_files(files, deadline_seconds=30 if task.bundle_id else None,
                                         identities=task.owned_files):
            raise OSError("Не удалось удалить файлы задачи")
        with self._lock:
            if task.download_checkpoint is not None and self._extension_stream_tasks.get(task.download_checkpoint.key) == task_id:
                with task.download_checkpoint.acquire():
                    task.download_checkpoint.discard()
        self._remove_empty_task_folder(task)

        with self._lock:
            self._tasks.pop(task_id, None)
            if task.request_id is not None:
                self._receipts.write(task.request_id, RequestReceipt(state="cancelled"))
            self._extension_sources.pop(task_id, None)
            if task.download_checkpoint is not None and self._extension_stream_tasks.get(task.download_checkpoint.key) == task_id:
                self._extension_stream_tasks.pop(task.download_checkpoint.key, None)
            stale_request_ids = [
                request_id
                for request_id, mapped_task_id in self._extension_request_tasks.items()
                if mapped_task_id == task_id
            ]
            for request_id in stale_request_ids:
                self._extension_request_tasks.pop(request_id, None)
        return True

    def _remove_empty_task_folder(self, task: TaskRecord) -> None:
        if (task.output_folder and task.output_folder != self.output_directory
                and task.output_folder.resolve() == task.output_folder
                and task.output_folder.is_relative_to(self.output_directory)):
            try:
                task.output_folder.rmdir()
            except OSError:
                pass

    def cancel_all(self) -> int:
        """Запрашивает отмену всех незавершённых задач и возвращает их число."""
        cancelled_count = 0
        with self._lock:
            self._stopping = True
            for task in self._tasks.values():
                if task.status not in {"pending", "running"}:
                    continue
                if task.download_checkpoint is not None and not task.cancel_event.is_set():
                    # Штатная остановка приложения сохраняет данные для следующего запуска.
                    # Кнопка отмены конкретной загрузки по-прежнему удаляет её части.
                    task.preserve_download.set()
                if task.request_id is not None and not task.cancel_event.is_set():
                    task.shutdown_requested = True
                task.cancel_event.set()
                task.message = "Отменяем операцию..."
                if task.task_id in self._waiting_downloads:
                    self._drop_waiting_download(task.task_id)
                    self._mark_cancelled(task)
                    self._remember_request_result(task)
                cancelled_count += 1
        return cancelled_count

    def _update(
        self,
        task_id: str,
        stage: str,
        progress: float | None,
        message: str,
        details: dict | None = None,
    ) -> None:
        with self._lock:
            task = self._tasks[task_id]
            if task.cancel_event.is_set():
                return
            if stage == "saving" and task.request_kind in {"stream", "browser"} and not task.publishing:
                self._write_request(task, "publishing")
                task.publishing = True
            if stage == "media_ready" and task.bundle_id and task.output_folder:
                state = load_state(task.output_folder)
                task.files = bundle_files(task.output_folder, state)
                task.media_ready = True
                if not task.media_files:
                    task.media_files = list(task.files)
                self._hydrate_bundle(task)
            if stage == "completed":
                # Файлы могут быть готовы во временной папке, но ещё не опубликованы
                # в downloads. Окончательные 100% выставляет только _finish_download.
                stage = "saving"
                progress = None
                message = "Проверяем и сохраняем итоговый файл"
            task.status = "running"
            if task.stage != stage:
                task.processed_seconds = None
                task.total_seconds = None
                task.eta_seconds = None
                task.downloaded_bytes = None
                task.total_bytes = None
                task.speed_bytes_per_second = None
            task.stage = stage
            task.progress = (
                None
                if progress is None
                else min(MAX_ACTIVE_TASK_PROGRESS, max(0, round(progress, 1)))
            )
            task.message = message
            if details:
                for field_name in (
                    "processed_seconds",
                    "total_seconds",
                    "eta_seconds",
                    "downloaded_bytes",
                    "total_bytes",
                    "speed_bytes_per_second",
                    "video_quality",
                ):
                    if field_name in details:
                        setattr(task, field_name, details[field_name])

    def _run_video_download(
        self,
        task_id: str,
        url: str,
        height: int,
        start_seconds: float | None,
        end_seconds: float | None,
    ) -> None:
        task = self._tasks[task_id]
        try:
            arguments = (
                url,
                height,
                self.output_directory,
                lambda stage, progress, message, details=None: self._update(
                    task_id, stage, progress, message, details
                ),
                task.cancel_event,
            )
            if start_seconds is None:
                path = download_video(*arguments)
            else:
                path = download_video(
                    *arguments,
                    start_seconds=start_seconds,
                    end_seconds=end_seconds,
                )
            self._finish_download(task, path, "Видео успешно сохранено")
        except DownloadCancelled:
            with self._lock:
                self._mark_cancelled(task)
        except Exception as exc:
            logger.exception("Ошибка фоновой задачи %s", task_id)
            with self._lock:
                task.status = "failed"
                task.stage = "error"
                task.error = (redact_diagnostics(str(exc)) if isinstance(exc, VideoAnalysisError)
                              else "Не удалось обработать видео. Проверьте доступ к папке загрузок и повторите попытку")
                task.message = "Не удалось скачать видео"

    def _run_audio_download(
        self,
        task_id: str,
        url: str,
        output_format: str,
        bitrate_kbps: int,
        start_seconds: float | None,
        end_seconds: float | None,
    ) -> None:
        task = self._tasks[task_id]
        try:
            arguments = (
                url,
                output_format,
                bitrate_kbps,
                self.output_directory,
                lambda stage, progress, message, details=None: self._update(
                    task_id, stage, progress, message, details
                ),
                task.cancel_event,
            )
            if start_seconds is None:
                path = download_audio(*arguments)
            else:
                path = download_audio(
                    *arguments,
                    start_seconds=start_seconds,
                    end_seconds=end_seconds,
                )
            self._finish_download(task, path, "Аудио успешно сохранено", role="audio")
        except DownloadCancelled:
            with self._lock:
                self._mark_cancelled(task)
        except Exception as exc:
            logger.exception("Ошибка загрузки аудио %s", task_id)
            with self._lock:
                task.status = "failed"
                task.stage = "error"
                task.error = (redact_diagnostics(str(exc)) if isinstance(exc, VideoAnalysisError)
                              else "Не удалось обработать аудио. Проверьте доступ к папке загрузок и повторите попытку")
                task.message = "Не удалось скачать аудио"

    def _run_extension_download(
        self,
        task_id: str,
        stream_url: str,
        title: str,
        stream_kind: str,
        request_headers: dict[str, str],
        include_transcription: bool = False,
        instagram_media_url: str | None = None,
        instagram_options: dict | None = None,
    ) -> None:
        task = self._tasks[task_id]
        try:
            if canonical_instagram_url(stream_url):
                files = download_instagram_bundle(
                    stream_url, title, request_headers, self.output_directory,
                    lambda stage, progress, message, details=None: self._update(
                        task_id, stage, progress, message, details),
                    task.cancel_event, include_transcription=include_transcription,
                    media_url=instagram_media_url,
                    **(instagram_options or {}),
                )
                with self._lock:
                    task.output_folder = files[0].parent
                    task.files = files
                    self._hydrate_bundle(task)
                    if task.discard_download:
                        return
                    if not task.cancel_event.is_set():
                        task.files = files
                        task.status = task.stage = "completed"
                        task.progress = 100
                        task.message = "Видео, аудио и транскрибация сохранены в одной папке" if include_transcription else "Видео со звуком сохранено в папке ролика"
                        if task.include_details and task.details_status in {"limited", "error"}:
                            task.message += ". Часть данных Instagram недоступна"
                        return
                    self._prepare_cancelled_output_cleanup(task, files)
                self._run_cancelled_output_cleanup(task_id, files)
                return
            checkpoint = task.download_checkpoint
            with checkpoint.acquire() if checkpoint is not None else nullcontext():
                if checkpoint is not None:
                    checkpoint.set_owner(task.task_id)
                path = download_extension_stream(
                    stream_url,
                    title,
                    stream_kind,
                    request_headers,
                    self.output_directory,
                    lambda stage, progress, message, details=None: self._update(
                        task_id, stage, progress, message, details
                    ),
                    task.cancel_event,
                    checkpoint=checkpoint,
                    preserve_on_cancel=task.preserve_download,
                    file_callback=(lambda path: self._record_extension_output(task, path)) if task.request_id else None,
                )
            if task.preserve_download.is_set():
                # При остановке приложения уже опубликованный файл сохраняется.
                task.cancel_event.clear()
            self._finish_download(task, path, "Видео со страницы успешно сохранено")
        except DownloadCancelled:
            with self._lock:
                if task.discard_download:
                    return
                if task.media_ready and task.bundle_id:
                    task.preserved_paths.update(path.resolve() for path in task.media_files)
                    self._mark_cancelled(task)
                    task.files = [path for path in task.media_files if path.is_file()]
                    self._hydrate_bundle(task)
                    task.message = "Транскрибация отменена. Видео и сведения сохранены в папке ролика"
                elif task.preserve_download.is_set() and task.download_checkpoint is not None and task.download_checkpoint.has_data():
                    task.status = "failed"
                    task.stage = "error"
                    task.can_resume = True
                    task.message = "Скачанные части сохранены для продолжения загрузки"
                    task.error = "Откройте страницу с видео и выберите тот же поток после запуска StreamDock"
                else:
                    self._mark_cancelled(task)
        except Exception as exc:
            logger.exception("Ошибка загрузки потока в задаче %s", task_id)
            with self._lock:
                if isinstance(exc, InstagramDownloadError):
                    task.files = exc.files
                    task.output_folder = exc.folder
                    try:
                        self._hydrate_bundle(task)
                    except Exception:
                        logger.exception("Состояние частичной сборки недоступно")
                if task.discard_download:
                    return
                task.status = "failed"
                task.stage = "error"
                task.error = str(exc) if isinstance(exc, (VideoAnalysisError, MediaDnsError)) else "Не удалось скачать видео. Обновите страницу и попробуйте снова"
                saved_video = any(task.file_roles.get(path.resolve()) == "video" for path in task.files)
                task.message = "Видео сохранено, обработка не завершена" if saved_video else "Не удалось скачать видео со страницы"
                if task.download_checkpoint is not None:
                    task.can_resume = task.download_checkpoint.has_data()
                    task.speed_bytes_per_second = task.eta_seconds = None
                    if task.can_resume:
                        saved = task.download_checkpoint.load_progress()
                        task.progress = saved.get("progress", task.progress)
                        task.downloaded_bytes = saved.get("downloaded_bytes", task.downloaded_bytes)
                        task.total_bytes = saved.get("total_bytes", task.total_bytes)
                        task.message = "Загрузка прервана. Скачанные части сохранены"
        finally:
            self._end_extension_request(task)

    def _run_transcription(
        self,
        task_id: str,
        url: str,
        engine: str,
        model_name: str,
        language: str,
        formats: tuple[str, ...],
        include_timestamps: bool,
        paragraphize: bool,
        remove_short_fragments: bool,
        text_source: str,
        custom_terms: tuple[str, ...],
        diarize_speakers: bool,
        speaker_count: int | None,
        start_seconds: float | None,
        end_seconds: float | None,
    ) -> None:
        task = self._tasks[task_id]
        try:
            options = {
                "engine": engine,
                "model_name": model_name,
                "language": language,
                "formats": formats,
                "include_timestamps": include_timestamps,
                "paragraphize": paragraphize,
                "remove_short_fragments": remove_short_fragments,
                "text_source": text_source,
                "custom_terms": custom_terms,
                "diarize_speakers": diarize_speakers,
                "speaker_count": speaker_count,
            }
            if start_seconds is not None:
                options.update(
                    start_seconds=start_seconds,
                    end_seconds=end_seconds,
                )
            files = transcribe_video(
                url,
                self.output_directory,
                lambda stage, progress, message, details=None: self._update(
                    task_id, stage, progress, message, details
                ),
                task.cancel_event,
                **options,
            )
            self._finish_transcription(task, files, "Транскрибация успешно сохранена")
        except DownloadCancelled:
            with self._lock:
                task.status = "cancelled"
                task.stage = "cancelled"
                task.message = "Операция отменена"
        except TranscriptionError as exc:
            logger.exception("Ошибка транскрибации %s", task_id)
            with self._lock:
                task.status = "failed"
                task.stage = "error"
                task.error = str(exc)
                task.message = "Не удалось создать транскрибацию"
        except Exception:
            logger.exception("Непредвиденная ошибка транскрибации %s", task_id)
            with self._lock:
                task.status = "failed"
                task.stage = "error"
                task.error = "Произошла внутренняя ошибка транскрибации"
                task.message = "Не удалось создать транскрибацию"

    def _run_queue_task(
        self,
        task_id: str,
        items: tuple[dict[str, str | None], ...],
        action: str,
        height: int,
        output_format: str,
        bitrate_kbps: int,
        engine: str,
        model_name: str,
        language: str,
        formats: tuple[str, ...],
        include_timestamps: bool,
        paragraphize: bool,
        remove_short_fragments: bool,
        text_source: str,
        custom_terms: tuple[str, ...],
        diarize_speakers: bool,
        speaker_count: int | None,
    ) -> None:
        task = self._tasks[task_id]
        output_files: list[Path] = []
        total_items = len(items)

        try:
            for position, item in enumerate(items, start=1):
                if task.cancel_event.is_set():
                    raise DownloadCancelled("Операция отменена")

                url = str(item["url"])
                title = str(item.get("title") or f"Элемент {position}")
                self._update(
                    task_id,
                    "queue",
                    (position - 1) / total_items * 100,
                    f"{position}/{total_items}: начинаем обработку «{title}»",
                )

                def report_progress(
                    stage: str,
                    progress: float | None,
                    message: str,
                    details: dict | None = None,
                    *,
                    item_position: int = position,
                ) -> None:
                    nested_progress = 0.0 if progress is None else min(100.0, max(0.0, progress))
                    overall_progress = (
                        (item_position - 1) + nested_progress / 100
                    ) / total_items * 100
                    self._update(
                        task_id,
                        f"queue_{stage}",
                        overall_progress,
                        f"{item_position}/{total_items}: {message}",
                        details,
                    )

                try:
                    if action == "video":
                        created: Path | list[Path] = download_video(
                            url,
                            height,
                            self.output_directory,
                            report_progress,
                            task.cancel_event,
                        )
                    elif action == "audio":
                        created = download_audio(
                            url,
                            output_format,
                            bitrate_kbps,
                            self.output_directory,
                            report_progress,
                            task.cancel_event,
                        )
                    else:
                        created = transcribe_video(
                            url,
                            self.output_directory,
                            report_progress,
                            task.cancel_event,
                            engine=engine,
                            model_name=model_name,
                            language=language,
                            formats=formats,
                            include_timestamps=include_timestamps,
                            paragraphize=paragraphize,
                            remove_short_fragments=remove_short_fragments,
                            text_source=text_source,
                            custom_terms=custom_terms,
                            diarize_speakers=diarize_speakers,
                            speaker_count=speaker_count,
                        )

                    created_files = created if isinstance(created, list) else [created]
                    with self._lock:
                        task.remember_files(created_files)
                        output_files.extend(created_files)
                    if task.cancel_event.is_set():
                        raise DownloadCancelled("Операция отменена")
                except DownloadCancelled:
                    raise
                except Exception as exc:
                    logger.exception(
                        "Ошибка элемента %s (%s) в пакетной задаче %s",
                        position,
                        title,
                        task_id,
                    )
                    if isinstance(exc, (VideoAnalysisError, TranscriptionError)):
                        public_message = redact_diagnostics(str(exc))
                    else:
                        public_message = "Не удалось обработать этот элемент"
                    with self._lock:
                        task.item_errors.append({"title": title, "message": public_message})

            with self._lock:
                if task.cancel_event.is_set():
                    raise DownloadCancelled("Операция отменена")
                task.files = output_files
                if action == "transcription":
                    self._set_transcript_files(task, output_files)
                else:
                    task.file_roles = {path: action for path in output_files}
                if output_files:
                    task.status = "completed"
                    task.stage = "completed"
                    task.progress = 100
                    completed_items = total_items - len(task.item_errors)
                    task.message = f"Очередь обработана: {completed_items} из {total_items}"
                    if task.item_errors:
                        task.message += f". Ошибок: {len(task.item_errors)}"
                else:
                    task.status = "failed"
                    task.stage = "error"
                    task.progress = 100
                    task.error = "Не удалось обработать ни одного элемента очереди"
                    task.message = "Очередь завершилась с ошибками"
        except DownloadCancelled:
            with self._lock:
                if output_files:
                    self._prepare_cancelled_output_cleanup(task, output_files)
                else:
                    self._mark_cancelled(task)
                    return
            self._run_cancelled_output_cleanup(task_id, output_files)
        except Exception:
            logger.exception("Непредвиденная ошибка пакетной задачи %s", task_id)
            with self._lock:
                task.status = "failed"
                task.stage = "error"
                task.error = "Произошла внутренняя ошибка обработки очереди"
                task.message = "Не удалось обработать очередь"

    @staticmethod
    def _remove_temporary_upload(path: Path, identity: tuple[int, int]) -> None:
        try:
            stat = path.lstat()
            if (stat.st_dev, stat.st_ino) != identity or path.resolve() != path:
                return
            path.unlink()
            # Папку удаляем только пустой, даже если туда успели добавить другой файл.
            if not any(path.parent.iterdir()):
                path.parent.rmdir()
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Не удалось удалить временную копию медиафайла", exc_info=True)

    def _run_file_transcription(
        self,
        task_id: str,
        source_path: Path,
        original_name: str,
        engine: str,
        model_name: str,
        language: str,
        formats: tuple[str, ...],
        include_timestamps: bool,
        paragraphize: bool,
        remove_short_fragments: bool,
        custom_terms: tuple[str, ...],
        diarize_speakers: bool,
        speaker_count: int | None,
        upload_identity: tuple[int, int] | None,
    ) -> None:
        task = self._tasks[task_id]
        try:
            options = dict(
                engine=engine, model_name=model_name, language=language, formats=formats,
                include_timestamps=include_timestamps, paragraphize=paragraphize,
                remove_short_fragments=remove_short_fragments, custom_terms=custom_terms,
                diarize_speakers=diarize_speakers, speaker_count=speaker_count,
            )
            report = lambda stage, progress, message, details=None: self._update(task_id, stage, progress, message, details)
            try:
                if task.bundle_id:
                    files = transcribe_saved_instagram_bundle(
                        self.output_directory, task.bundle_id, report, task.cancel_event,
                        transcription_options=options, reuse_existing=False,
                    )
                else:
                    files = transcribe_local_file(
                        source_path, original_name, self.output_directory, report, task.cancel_event, **options,
                    )
            finally:
                if upload_identity is not None:
                    self._remove_temporary_upload(source_path, upload_identity)
            self._finish_transcription(task, files, "Транскрибация локального файла успешно сохранена")
        except DownloadCancelled:
            with self._lock:
                task.status = "cancelled"
                task.stage = "cancelled"
                task.message = "Операция отменена"
        except InstagramDownloadError as exc:
            logger.exception("Ошибка локальной транскрибации комплекта %s", task_id)
            with self._lock:
                task.status, task.stage = "failed", "error"
                task.error = str(exc)
                task.message = "Видео сохранено, транскрибация не завершена"
                task.files = exc.files
                self._hydrate_bundle(task)
        except TranscriptionError as exc:
            logger.exception("Ошибка транскрибации локального файла %s", task_id)
            with self._lock:
                task.status = "failed"
                task.stage = "error"
                task.error = str(exc)
                task.message = "Не удалось создать транскрибацию"
        except Exception:
            logger.exception("Непредвиденная ошибка транскрибации локального файла %s", task_id)
            with self._lock:
                task.status = "failed"
                task.stage = "error"
                task.error = "Произошла внутренняя ошибка транскрибации"
                task.message = "Не удалось создать транскрибацию"


task_manager = TaskManager()
