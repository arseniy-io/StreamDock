"""Только сеть/медиа. Запускается supervisor, не создаёт второй сервер или процесс моделей."""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from threading import Event
from urllib.parse import urljoin

from app.services.downloader import VideoAnalysisError
from app.services.extension_downloader import MediaDnsError, download_extension_stream, validate_public_media_url
from app.services.instagram import is_instagram_media_url
from app.services.instagram_details import normalize_ytdlp
from app.config import DOWNLOADS_DIR


def emit(**message):
    print(json.dumps(message, ensure_ascii=True), flush=True)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def image_extension(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    raise VideoAnalysisError("Источник вернул неподдерживаемый формат обложки")


def cover(payload):
    deadline = time.monotonic() + 9
    opener = urllib.request.build_opener(NoRedirect())
    url = payload["url"]
    for redirect in range(4):
        if not is_instagram_media_url(url):
            raise VideoAnalysisError("Обложка ведёт за пределы подтверждённого CDN Instagram")
        url = validate_public_media_url(url)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise VideoAnalysisError("Истекло время получения обложки")
        try:
            # Ни Cookie, ни Authorization, ни заголовки страницы сюда не передаются.
            response = opener.open(urllib.request.Request(url, headers={"User-Agent": "StreamDock", "Accept": "image/*"}), timeout=remaining)
        except urllib.error.HTTPError as exc:
            if exc.code in {301, 302, 303, 307, 308} and redirect < 3 and exc.headers.get("Location"):
                url = urljoin(url, exc.headers["Location"])
                exc.close()
                continue
            raise VideoAnalysisError("Обложка Instagram сейчас недоступна") from exc
        with response:
            if response.headers.get_content_type() not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
                raise VideoAnalysisError("Источник не вернул изображение обложки")
            declared = response.headers.get("Content-Length")
            if declared and int(declared) > 10 * 1024 * 1024:
                raise VideoAnalysisError("Обложка превышает допустимые 10 МБ")
            data = bytearray()
            while True:
                if time.monotonic() >= deadline:
                    raise VideoAnalysisError("Истекло время получения обложки")
                block = response.read(64 * 1024)
                if not block:
                    break
                data.extend(block)
                if len(data) > 10 * 1024 * 1024:
                    raise VideoAnalysisError("Обложка превышает допустимые 10 МБ")
            extension = image_extension(data)
            destination = Path(payload["directory"]) / f"Обложка{extension}"
            destination.write_bytes(data)
            return {"path": str(destination.resolve())}
    raise VideoAnalysisError("Обложка содержит слишком много перенаправлений")


def main():
    try:
        payload = json.loads(sys.stdin.readline())
        directory = Path(payload["directory"]).resolve()
        if not directory.is_relative_to(DOWNLOADS_DIR.resolve()) or not directory.name.startswith(".instagram-worker-"):
            raise VideoAnalysisError("Рабочая папка Instagram находится вне downloads")
        if payload["operation"] == "cover":
            result = cover(payload)
        elif payload["operation"] == "download":
            def metadata(info, observed_at):
                details = normalize_ytdlp(info, payload["url"], observed_at)
                if details is not None:
                    emit(type="metadata", details=details.model_dump(mode="json"))

            options = dict(payload["options"])
            if payload["include_details"]:
                options["metadata_callback"] = metadata
            folder = Path(payload["directory"])
            for attempt in range(3):
                try:
                    result_path = download_extension_stream(payload["url"], payload["title"], payload["kind"], payload["headers"],
                        folder, lambda stage, percent, message, details=None: emit(type="progress", stage=stage, percent=percent, message=message, details=details),
                        Event(), work_directory_override=folder / "raw", probe_timeout=20,
                        duration_callback=lambda duration: emit(type="duration", seconds=duration), **options)
                    break
                except MediaDnsError:
                    if attempt == 2:
                        raise
                    emit(type="progress", stage="preparing", percent=None,
                         message="Восстанавливаем соединение с Instagram")
                    time.sleep(0.5 * (attempt + 1))
            result = {"path": str(result_path)}
        else:
            raise VideoAnalysisError("Неизвестная операция Instagram")
        emit(type="result", result=result)
    except MediaDnsError as exc:
        emit(type="error", code="dns-resolution-failed", hostname=exc.hostname, message=str(exc))
    except Exception as exc:
        emit(type="error", message=str(exc) if isinstance(exc, VideoAnalysisError) else "Не удалось получить данные Instagram")


if __name__ == "__main__":
    main()
