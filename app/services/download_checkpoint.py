"""Сохранённые части потока без URL, cookies и заголовков авторизации."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import time
from urllib.parse import parse_qs, urldefrag, urlsplit

from app.services.file_manager import replace_file_with_retry
from app.services.youtube import canonical_youtube_url


class DownloadCheckpoint:
    def __init__(self, output_directory: Path, source_url: str = "", *, saved_key: str | None = None) -> None:
        self.output_directory = output_directory.resolve()
        identity = urldefrag(source_url)[0]
        parsed = urlsplit(identity)
        host = (parsed.hostname or "").lower()
        self.renewable_url = (host == "kinescope.io" or host.endswith(".kinescope.io")) and parsed.path.endswith("/master.m3u8")
        self.youtube_url = canonical_youtube_url(source_url)
        if self.renewable_url:
            # У полного плейлиста Kinescope доступ может обновиться без изменения
            # самого потока. Совместимость дорожек проверяется до чтения .part.
            identity = parsed._replace(query="").geturl()
        if saved_key is not None and not re.fullmatch(r"[a-f0-9]{64}", saved_key):
            raise ValueError("Некорректный идентификатор сохранённых частей")
        self.key = saved_key or hashlib.sha256(identity.encode("utf-8")).hexdigest()
        self.root = self.output_directory / ".streamdock-partials"
        self.directory = self.root / self.key
        self.media_directory = self.directory / "media"
        self.owner_path = self.root / f"{self.key}.owner.json"
        self._last_saved = 0.0
        self._progress: dict = {}

    def _check_paths(self) -> None:
        for path in (self.root, self.directory, self.media_directory):
            if path.resolve() != path.absolute() or not path.resolve().is_relative_to(self.output_directory):
                raise ValueError("Папка незавершённой загрузки недоступна")

    @contextmanager
    def acquire(self, *, create_media: bool = True):
        """Одна запись в части, включая разные процессы приложения."""
        self._check_paths()
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / f"{self.key}.lock").open("a+b") as lock:
            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise ValueError("Этот поток уже скачивается. Откройте его текущую загрузку") from exc
            try:
                if create_media:
                    self.media_directory.mkdir(parents=True, exist_ok=True)
                yield self
            finally:
                lock.seek(0)
                if os.name == "nt":
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def has_data(self) -> bool:
        self._check_paths()
        return self.media_directory.exists() and any(
            path.is_file() and path.stat().st_size > 0
            and path.suffix not in {".ytdl", ".json"}
            for path in self.media_directory.iterdir()
        )

    def load_progress(self) -> dict:
        self._check_paths()
        path = self.directory / "progress.json"
        try:
            if path.stat().st_size > 4096:
                return {}
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                return {}
            progress = {
                key: number for key in ("progress", "downloaded_bytes", "total_bytes")
                if type(number := value.get(key)) in {int, float} and number >= 0
            }
            quality = value.get("video_quality")
            if type(quality) is int and quality > 0:
                progress["video_quality"] = quality
            return progress
        except (OSError, ValueError):
            return {}

    def verify_source(self, info: dict) -> None:
        """Не смешивает дорожки при смене качества или содержимого плейлиста."""
        fields = ("format_id", "ext", "width", "height", "fps", "vcodec", "acodec", "asr", "audio_channels", "filesize")
        formats = info.get("requested_formats") or [info]
        tracks = []
        legacy_tracks = []
        for value in formats:
            track = {key: value.get(key) for key in fields}
            address = urlsplit(str(value.get("url") or ""))
            track["source"] = address._replace(query="", fragment="").geturl() if self.renewable_url else address.geturl()
            legacy_tracks.append(dict(track))
            host = (address.hostname or "").lower()
            if (self.youtube_url and address.scheme == "https" and host.endswith(".googlevideo.com")
                    and address.path == "/videoplayback"):
                query = parse_qs(address.query)
                names = ("id", "itag", "lmt", "clen")
                if all(len(query.get(name, ())) == 1 for name in names):
                    # Compare identity of the bytes, not the CDN edge or signed expiry.
                    track["source"] = {name: query[name][0] for name in names}
                    track["source"]["range"] = query.get("range")
            tracks.append(track)

        def signature(items):
            return hashlib.sha256(json.dumps({"id": info.get("id"), "duration": info.get("duration"),
                                              "tracks": items}, sort_keys=True).encode("utf-8")).hexdigest()

        expected = {"signature": signature(tracks)}
        path = self.directory / "source.json"
        self._check_paths()
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            previous = None
        except (OSError, ValueError) as exc:
            raise ValueError("Не удалось проверить сохранённые части. Удалите их перед новой загрузкой") from exc
        if previous is None and self.has_data():
            raise ValueError("Для этих частей нет данных о дорожках. Удалите их перед новой загрузкой")
        # Older checkpoints can be upgraded only if their full source still matches.
        if previous is not None and previous not in (expected, {"signature": signature(legacy_tracks)}):
            raise ValueError("Источник или качество видео изменились. Скачанные части сохранены; удалите их перед загрузкой нового варианта")
        if previous != expected:
            self._write_json(path, expected)

    def _write_json(self, path: Path, value: dict) -> None:
        self._check_paths()
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        if path.resolve() != path or temporary.resolve() != temporary:
            raise ValueError("Папка незавершённой загрузки недоступна")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        replace_file_with_retry(temporary, path)

    def set_owner(self, task_id: str) -> None:
        self._write_json(self.owner_path, {"task_id": task_id})

    def owner(self) -> str | None:
        self._check_paths()
        path = self.owner_path
        if path.resolve() != path:
            raise ValueError("Не удалось проверить владельца сохранённых частей")
        try:
            with path.open("rb") as stream:
                value = json.loads(stream.read(1025))
        except FileNotFoundError:
            return None
        if not isinstance(value, dict) or not isinstance(value.get("task_id"), str):
            raise ValueError("Не удалось проверить владельца сохранённых частей")
        return value["task_id"]

    def update(self, progress: float | None, details: dict) -> None:
        self._progress = {"progress": progress, **{
            key: details.get(key) for key in ("downloaded_bytes", "total_bytes", "video_quality")
        }}
        if time.monotonic() - self._last_saved >= 1:
            self.flush()

    def flush(self) -> None:
        if not self._progress:
            return
        self._write_json(self.directory / "progress.json", self._progress)
        self._last_saved = time.monotonic()

    def discard(self) -> None:
        self._check_paths()
        if self.directory.exists():
            shutil.rmtree(self.directory)
        self.owner_path.unlink(missing_ok=True)
