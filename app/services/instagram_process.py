"""Конечные сроки для принадлежащих задаче процессов, включая DNS и дочерний FFmpeg."""
from __future__ import annotations

import ctypes
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from threading import Event, Thread

from app.config import BASE_DIR
from app.services.downloader import DownloadCancelled, VideoAnalysisError

logger = logging.getLogger(__name__)


class OwnedProcessJob:
    """На Windows закрытие Job Object завершает только дерево нашего worker."""
    def __init__(self, process):
        self.handle = None
        if os.name != "nt":
            return
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IoCounters(ctypes.Structure):
            _fields_ = [(key, ctypes.c_uint64) for key in
                        ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self.kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self.kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = self.kernel.CreateJobObjectW(None, None)
        if not handle:
            raise OSError("Не удалось подготовить безопасное ограничение процесса")
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (not self.kernel.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits))
                or not self.kernel.AssignProcessToJobObject(handle, wintypes.HANDLE(int(process._handle)))):
            self.kernel.CloseHandle(handle)
            raise OSError("Не удалось привязать рабочий процесс к задаче")
        self.handle = handle

    def close(self):
        if self.handle is not None:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def stop_owned_process(process, job=None):
    if process.poll() is None:
        process.terminate()
    if job is not None:
        job.close()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def cleanup_owned_directory(directory: Path, parent: Path, *, seconds: float = 30):
    if directory.resolve().parent != parent.resolve() or not directory.name.startswith(".instagram-worker-"):
        raise ValueError("Отказ от очистки посторонней папки")
    deadline = time.monotonic() + seconds
    while directory.exists():
        try:
            shutil.rmtree(directory)
        except OSError:
            if time.monotonic() >= deadline:
                raise VideoAnalysisError(f"Не удалось удалить временные файлы {directory.name}. Готовые файлы сохранены")
            time.sleep(0.1)


def run_worker(payload: dict, cancel: Event, *, seconds: float, progress=None, metadata=None, worker_command=None) -> dict:
    """Секреты идут только в stdin. Worker не импортирует/не запускает модели и TaskManager."""
    process = subprocess.Popen(worker_command or [sys.executable, "-m", "app.services.instagram_worker"], cwd=str(BASE_DIR),
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               text=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    job = None
    messages = queue.Queue()
    result = None
    deadline = time.monotonic() + seconds
    processing_deadline = None
    media_duration = 0
    reader = None
    try:
        job = OwnedProcessJob(process)
        process.stdin.write(json.dumps(payload, ensure_ascii=True) + "\n")
        process.stdin.close()

        def read_messages():
            try:
                for line in process.stdout:
                    if len(line) > 1_000_000:
                        messages.put({"type": "error", "message": "Слишком большой ответ рабочего процесса"})
                        break
                    try:
                        messages.put(json.loads(line))
                    except (ValueError, TypeError):
                        messages.put({"type": "error", "message": "Некорректный ответ рабочего процесса"})
            except (UnicodeError, OSError):
                logger.exception("Ошибка чтения сообщений рабочего процесса Instagram")
                messages.put({"type": "error", "message": "Не удалось прочитать сообщение рабочего процесса Instagram"})
            finally:
                messages.put({"type": "eof"})

        reader = Thread(target=read_messages, daemon=True, name=f"instagram-reader-{process.pid}")
        reader.start()
        while True:
            if cancel.is_set():
                raise DownloadCancelled("Загрузка отменена")
            if time.monotonic() >= min(deadline, processing_deadline or deadline):
                raise VideoAnalysisError("Истекло время обработки Instagram. Рабочий процесс остановлен; готовые файлы сохранены")
            try:
                message = messages.get(timeout=0.1)
            except queue.Empty:
                continue
            kind = message.get("type")
            if kind == "duration" and type(message.get("seconds")) in {int, float}:
                media_duration = max(0, message["seconds"])
            elif kind == "metadata":
                raw = message["details"]
                duration_field = raw.get("fields", {}).get("original_duration", {})
                if type(duration_field.get("value")) in {int, float}:
                    media_duration = duration_field["value"]
                if metadata is not None:
                    try:
                        metadata(raw)
                    except DownloadCancelled:
                        raise
                    except Exception:
                        logger.exception("Ошибка необязательного callback сведений Instagram")
                        if progress:
                            progress("details", None, "Часть сведений Instagram недоступна",
                                     {"details_warning": "Не удалось сохранить сведения Instagram"})
            elif kind == "progress" and progress is not None:
                if message["stage"] == "processing" and processing_deadline is None:
                    processing_deadline = time.monotonic() + min(1800, max(120, 4 * media_duration))
                progress(message["stage"], message.get("percent"), message["message"], message.get("details"))
            elif kind == "result":
                result = message["result"]
            elif kind == "error":
                raise VideoAnalysisError(message.get("message") or "Не удалось обработать Instagram")
            elif kind == "eof":
                process.wait(timeout=5)
                if process.returncode or result is None:
                    raise VideoAnalysisError("Рабочий процесс Instagram завершился без результата")
                return result
    finally:
        stop_owned_process(process, job)
        if reader is not None:
            reader.join(timeout=5)
        for stream in (process.stdout, process.stdin):
            if stream is not None and not stream.closed:
                stream.close()


def bounded_instagram_download(stream_url, title, stream_kind, headers, folder, progress, cancel, *, metadata_callback=None, **options):
    staging = Path(tempfile.mkdtemp(prefix=".instagram-worker-", dir=folder))
    try:
        result = run_worker({"operation": "download", "url": stream_url, "title": title, "kind": stream_kind,
                             "headers": headers, "directory": str(staging), "options": options,
                             "include_details": metadata_callback is not None}, cancel, seconds=1800,
                            progress=progress, metadata=metadata_callback)
        source = Path(result["path"]).resolve()
        if source.parent != staging.resolve() or not source.is_file() or not source.stat().st_size:
            raise VideoAnalysisError("Рабочий процесс вернул некорректный файл")
        destination = folder / source.name
        destination.touch(exist_ok=False)
        try:
            os.replace(source, destination)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return destination.resolve()
    finally:
        cleanup_owned_directory(staging, folder)


def download_cover(url, folder, cancel):
    staging = Path(tempfile.mkdtemp(prefix=".instagram-worker-", dir=folder))
    try:
        result = run_worker({"operation": "cover", "url": url, "directory": str(staging)}, cancel, seconds=10)
        source = Path(result["path"]).resolve()
        if source.parent != staging.resolve() or not source.is_file():
            raise VideoAnalysisError("Некорректный файл обложки")
        destination = folder / source.name
        destination.touch(exist_ok=False)
        try:
            os.replace(source, destination)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return destination.resolve()
    finally:
        cleanup_owned_directory(staging, folder)
