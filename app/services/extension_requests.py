"""Small on-disk receipts for extension requests; no URLs or session headers."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from app.models.schemas import QueueEntry
from app.services.file_manager import replace_file_with_retry


REQUEST_ID = r"^[a-zA-Z0-9_-]{8,64}$"
RequestState = Literal["active", "publishing", "interrupted", "completed", "failed", "cancelling", "cancel_failed", "cancelled"]
RequestKind = Literal["stream", "instagram", "browser"]
logger = logging.getLogger(__name__)


class RequestRejected(ValueError):
    """The app did not start a new transfer for this request."""


class AppStopping(RuntimeError):
    """The app is no longer accepting new work in this process."""


class SavedFile(BaseModel):
    path: str
    device: int
    inode: int
    role: str


class RequestReceipt(BaseModel):
    state: RequestState
    kind: RequestKind | None = None
    fingerprint: str | None = None
    bundle_id: str | None = None
    files: list[SavedFile] = Field(default_factory=list)
    video_quality: int | None = Field(default=None, gt=0)
    unconfirmed_output: bool = False
    error: str | None = None
    queue_entry: QueueEntry | None = None
    queue_updated_at: int = 0
    queue_hidden: bool = False


def request_fingerprint(*parts: object) -> str:
    encoded = json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()


class ExtensionReceipts:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.root = directory / ".streamdock-requests"
        self._queue: dict[str, RequestReceipt] | None = None

    def _path(self, request_id: str) -> Path:
        if not re.fullmatch(REQUEST_ID, request_id):
            raise ValueError("Некорректный номер запроса")
        path = self.root / f"{request_fingerprint(request_id)}.json"
        if path.resolve() != path:
            raise ValueError("Папка истории загрузок недоступна")
        return path

    def read(self, request_id: str) -> RequestReceipt | None:
        path = self._path(request_id)
        try:
            return self._read_file(path)
        except FileNotFoundError:
            return None
        except ValueError as exc:
            raise ValueError("Не удалось прочитать сохранённую задачу") from exc

    @staticmethod
    def _read_file(path: Path) -> RequestReceipt:
        # Windows может ненадолго заблокировать чтение при замене записи.
        for attempt in range(3):
            try:
                with path.open("rb") as stream:
                    raw = stream.read(64 * 1024 + 1)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(.02 * (attempt + 1))
                if path.resolve() != path:
                    raise ValueError("Папка истории загрузок недоступна")
        if len(raw) > 64 * 1024:
            raise ValueError("Слишком большая запись")
        return RequestReceipt.model_validate_json(raw)

    def queue(self) -> dict[str, RequestReceipt]:
        if self._queue is None:
            entries = {}
            locked = False
            if self.root.resolve() != self.root:
                raise ValueError("Папка истории загрузок недоступна")
            for path in self.root.glob("*.json"):
                if not re.fullmatch(r"[a-f0-9]{64}\.json", path.name) or path.resolve() != path:
                    continue
                try:
                    receipt = self._read_file(path)
                    if receipt.queue_entry and self._path(receipt.queue_entry.job_id) == path:
                        entries[receipt.queue_entry.job_id] = receipt
                except (OSError, ValueError) as exc:
                    if isinstance(exc, PermissionError):
                        locked = True
                    logger.warning("Не удалось прочитать запись очереди %s", path.name)
            if locked:
                # Не сохраняем неполную очередь до следующего запуска приложения.
                return entries
            self._queue = entries
        return self._queue.copy()

    def write(self, request_id: str, receipt: RequestReceipt) -> None:
        path = self._path(request_id)
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        if temporary.resolve() != temporary:
            raise ValueError("Папка истории загрузок недоступна")
        with temporary.open("w", encoding="utf-8") as stream:
            stream.write(receipt.model_dump_json())
            stream.flush()
            os.fsync(stream.fileno())
        replace_file_with_retry(temporary, path)
        if self._queue is not None:
            if receipt.queue_entry is None:
                self._queue.pop(request_id, None)
            else:
                self._queue[request_id] = receipt

    def file(self, path: Path, role: str) -> SavedFile:
        path = path.absolute()
        if path.resolve() != path or not path.is_relative_to(self.directory):
            raise ValueError("Файл загрузки находится вне папки результатов")
        stat = path.stat()
        return SavedFile(path=path.relative_to(self.directory).as_posix(),
                         device=stat.st_dev, inode=stat.st_ino, role=role)

    def restore_file(self, file: SavedFile) -> Path | None:
        path = self.directory / file.path
        try:
            if path.resolve() != path or not path.is_relative_to(self.directory) or not path.is_file():
                return None
            stat = path.stat()
            return path if (stat.st_dev, stat.st_ino) == (file.device, file.inode) else None
        except OSError:
            return None
