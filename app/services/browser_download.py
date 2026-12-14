"""Bounded, sequential transfer from a user-authorized browser tab."""
from __future__ import annotations

import logging
from collections.abc import Callable
import tempfile
import time
from pathlib import Path
from threading import Condition, Event

from app.services.downloader import DownloadCancelled, VideoAnalysisError, ProgressCallback
from app.services.extension_downloader import probe_media_tracks
from app.services.file_manager import publish_outputs, sanitize_filename


logger = logging.getLogger(__name__)
MAX_BROWSER_CHUNK = 512 * 1024
BROWSER_IDLE_TIMEOUT = 120
VIDEO_EXTENSIONS = {"video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov"}


class BrowserDownload:
    def __init__(self, filename: str, total: int, mime_type: str) -> None:
        self.total = total
        self.offset = 0
        self.filename = sanitize_filename(Path(filename).stem, fallback="Telegram video")
        self.extension = VIDEO_EXTENSIONS[mime_type]
        self._directory = tempfile.TemporaryDirectory(prefix="streamdock-telegram-")
        self.path = Path(self._directory.name) / ("video" + self.extension)
        self.path.touch()
        self._condition = Condition()
        self._last_activity = time.monotonic()
        self._error: str | None = None
        self._closed = False

    def append(self, offset: int, data: bytes, cancel_event: Event) -> int:
        with self._condition:
            if self._closed or self._error or cancel_event.is_set():
                raise ValueError("Загрузка уже остановлена")
            if not data or len(data) > MAX_BROWSER_CHUNK or offset < 0 or offset + len(data) > self.total:
                raise ValueError("Некорректный размер части видео")
            if offset < self.offset and offset + len(data) <= self.offset:
                # A lost HTTP acknowledgement may cause the browser to retry a part.
                with self.path.open("rb") as source:
                    source.seek(offset)
                    if source.read(len(data)) != data:
                        raise ValueError("Повторная часть видео отличается от сохранённой")
                return self.offset
            if offset != self.offset:
                raise ValueError("Нарушен порядок частей видео. Повторите загрузку")
            try:
                with self.path.open("ab") as target:
                    if target.tell() != self.offset or target.write(data) != len(data):
                        raise OSError("Не удалось подтвердить размер записанного блока")
            except OSError:
                self._error = "Не удалось записать часть видео. Проверьте свободное место на диске"
                self._condition.notify_all()
                raise
            self.offset += len(data)
            self._last_activity = time.monotonic()
            self._condition.notify_all()
            return self.offset

    def fail(self) -> None:
        with self._condition:
            self._error = "Нет доступа к видео во вкладке Telegram. Откройте видео и начните загрузку снова"
            self._condition.notify_all()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._directory.cleanup()

    def receive(self, output_directory: Path, progress: ProgressCallback, cancel_event: Event, *,
                file_callback: Callable[[Path], None] | None = None) -> Path:
        started = time.monotonic()
        with self._condition:
            self._last_activity = max(self._last_activity, started)
        try:
            while True:
                with self._condition:
                    if cancel_event.is_set():
                        raise DownloadCancelled("Загрузка отменена")
                    if self._error:
                        raise VideoAnalysisError(self._error)
                    if time.monotonic() - self._last_activity > BROWSER_IDLE_TIMEOUT:
                        raise VideoAnalysisError("Вкладка Telegram перестала передавать видео. Откройте её и повторите загрузку")
                    offset = self.offset
                    if offset == self.total:
                        self._closed = True
                        break
                    self._condition.wait(timeout=0.25)
                speed = offset / max(0.1, time.monotonic() - started)
                progress("downloading", offset * 100 / self.total,
                         "Скачиваем из Telegram. Оставьте вкладку с видео открытой",
                         {"downloaded_bytes": offset, "total_bytes": self.total,
                          "speed_bytes_per_second": speed,
                          "eta_seconds": (self.total - offset) / speed if speed else None})

            progress("processing", 99, "Проверяем видео из Telegram",
                     {"downloaded_bytes": self.total, "total_bytes": self.total})
            if self.path.stat().st_size != self.total:
                raise VideoAnalysisError("Размер полученного видео не совпал с размером из вкладки Telegram")
            has_video, has_audio, video_quality = probe_media_tracks(self.path)
            if not has_video:
                raise VideoAnalysisError("Telegram не передал целое видео. Откройте видео и повторите загрузку")
            if not has_audio:
                raise VideoAnalysisError("Источник Telegram передал видео без звуковой дорожки")
            progress("saving", 99, "Сохраняем видео из Telegram",
                     {"downloaded_bytes": self.total, "total_bytes": self.total, "video_quality": video_quality})
            output_directory.mkdir(parents=True, exist_ok=True)
            if cancel_event.is_set():
                raise DownloadCancelled("Загрузка отменена")
            with publish_outputs(output_directory, self.filename, {self.extension: self.path}) as paths:
                destination = paths[0]
                if file_callback is not None:
                    file_callback(destination)
                if cancel_event.is_set():
                    raise DownloadCancelled("Загрузка отменена")
                return destination
        finally:
            self.close()
