from __future__ import annotations

import gc
import ipaddress
import json
import locale
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import traceback
import urllib.request
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Callable
from urllib.parse import urlparse
from uuid import uuid4

import yt_dlp
from yt_dlp.networking.impersonate import ImpersonateTarget
from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.utils.networking import select_proxy

from app.services.downloader import (
    DownloadCancelled,
    FFMPEG_DIRECTORY,
    ProgressCallback,
    VIDEO_WITH_AUDIO_FILTERS,
    VideoAnalysisError,
    YTDLP_RUNTIME_OPTIONS,
    YtdlpProgressTracker,
    build_video_format_selector,
    validate_time_range,
    _cleanup_directory_when_released,
    download_progress_message,
)
from app.services.file_manager import finished_downloads, publish_outputs, sanitize_filename
from app.services.download_checkpoint import DownloadCheckpoint
from app.services.instagram import canonical_instagram_url, is_instagram_media_url
from app.services.kinescope_hls import configure_kinescope_hls_resume, is_fragment_timeout
from app.services.kinescope_ranges import KinescopeVersions, kinescope_range_urlopen
from app.services.youtube import canonical_youtube_url, set_youtube_session, youtube_session_cookies, youtube_sign_in_error


ALLOWED_HEADER_NAMES = {
    "authorization": "Authorization",
    "cookie": "Cookie",
    "origin": "Origin",
    "referer": "Referer",
    "user-agent": "User-Agent",
}
MAX_HEADER_VALUE_LENGTH = 16_384
MAX_HEADERS_TOTAL_LENGTH = 32_768
EXTENSION_CONCURRENT_FRAGMENTS = 3
STREAM_RETRY_DELAYS = (2, 5, 12)
logger = logging.getLogger(__name__)


class MediaDnsError(ValueError):
    """The OS resolver failed before any media request was made."""
    def __init__(self, hostname: str):
        self.hostname = hostname
        super().__init__(f"Windows не смог найти сервер {hostname} через DNS. "
                         "Проверьте DNS в настройках VPN; браузер может использовать другой DNS")


FileIdentity = tuple[int, int]


def _file_identity(path: Path) -> FileIdentity:
    stat = path.stat()
    return stat.st_dev, stat.st_ino


def _unlink_owned_file(
    path: Path,
    output_directory: Path,
    identity: FileIdentity,
    *,
    retry_until_removed: bool,
) -> bool:
    """Удаляет только созданный этой задачей файл и не трогает заменивший его чужой файл."""
    safe_path = path.resolve()
    if safe_path != path.absolute():
        return True
    if not safe_path.is_relative_to(output_directory.resolve()):
        logger.error("Отказ от удаления файла вне downloads: %s", safe_path)
        return False

    attempt = 0
    while True:
        try:
            if _file_identity(safe_path) != identity:
                logger.warning("Файл отменённой загрузки уже заменён другим: %s", safe_path)
                return True
            safe_path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            attempt += 1
            if attempt >= (300 if retry_until_removed else 30):
                return False
            time.sleep(0.1 if attempt < 30 else 0.5)


def normalize_extension_stream_url(url: str) -> str:
    """Выбирает постоянную ссылку YouTube или полный плейлист Kinescope."""
    youtube_url = canonical_youtube_url(url)
    if youtube_url:
        return youtube_url
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path
    if (host == "kinescope.io" or host.endswith(".kinescope.io")) and path.lower().endswith(
        "/media.m3u8"
    ):
        master_path = f"{path[:-len('media.m3u8')]}master.m3u8"
        return parsed._replace(path=master_path).geturl()
    return url.strip()


def _is_kinescope_stream_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host == "kinescope.io" or host.endswith(".kinescope.io")


def _configure_windows_curl_certs(ydl: yt_dlp.YoutubeDL) -> None:
    if os.name != "nt":
        return
    ansi_encoding = locale.getencoding()
    if ansi_encoding == locale.getpreferredencoding(False):
        return

    director = getattr(ydl, "_request_director", None)
    handler = director.handlers.get("CurlCFFI") if director is not None else None
    if handler is None:
        return

    import certifi
    from curl_cffi.const import CurlOpt
    from curl_cffi.curl import DEFAULT_CACERT

    create_session = handler._create_instance

    def create_instance(**kwargs):
        session = create_session(**kwargs)
        ca_file = session.verify if isinstance(session.verify, str) else DEFAULT_CACERT
        # curl_cffi использует кодировку Python для str, а DLL открывает CAfile
        # через Windows ANSI. Байтовые пути сохраняют прежний набор доверия.
        session.curl_options.update({
            CurlOpt.CAINFO: ca_file.encode(ansi_encoding),
            CurlOpt.PROXY_CAINFO: certifi.where().encode(ansi_encoding),
        })
        return session

    handler._create_instance = create_instance


def validate_media_url(url: str) -> str:
    """Проверяет адрес без сети; DNS проверяется внутри фоновой загрузки."""
    value = url.strip()
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Расширение передало некорректный адрес видеопотока")
    if parsed.username or parsed.password:
        raise ValueError("Адрес видеопотока не должен содержать логин или пароль")

    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        raise ValueError("Локальные сетевые адреса нельзя использовать как видеопоток")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Некорректный порт видеопотока") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Некорректный порт видеопотока")
    try:
        literal_ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        literal_ip = None
    if literal_ip is not None and not literal_ip.is_global:
        raise ValueError("Видеопоток ведёт во внутреннюю сеть и заблокирован для безопасности")
    return value


def _has_remote_dns_proxy(url: str) -> bool:
    """Повторяет выбор системного proxy в yt-dlp, включая исключения no_proxy."""
    proxies = urllib.request.getproxies()
    if "http" in proxies and "https" not in proxies:
        proxies["https"] = proxies["http"]
    proxy = select_proxy(url, proxies)
    if not proxy or proxy == "__noproxy__":
        return False
    parsed = urlparse(proxy if "://" in proxy else f"http://{proxy}")
    return bool(parsed.hostname and parsed.scheme in {"http", "https", "socks5h", "socks4a"})


def validate_public_media_url(url: str) -> str:
    """Проверяет внешний адрес с учётом DNS уже настроенного системного proxy."""
    value = validate_media_url(url)
    parsed = urlparse(value)
    host = parsed.hostname.lower().rstrip(".")

    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        # HTTP CONNECT и SOCKS с удалённым DNS передают имя серверу proxy.
        # Сбой Windows DNS не запрещает этот уже настроенный сетевой маршрут.
        # Исключение ограничено роликами YouTube, Instagram и его CDN.
        if (canonical_youtube_url(value) or canonical_instagram_url(value) or is_instagram_media_url(value)) and _has_remote_dns_proxy(value):
            logger.info("DNS Windows недоступен для %s; используем DNS настроенного proxy", host)
            return value
        raise MediaDnsError(host) from exc
    except (OSError, ValueError) as exc:
        raise ValueError("Не удалось проверить адрес видеопотока") from exc

    if not addresses:
        raise ValueError("Не удалось найти сервер видеопотока")
    for address in addresses:
        raw_ip = str(address[4][0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise ValueError("Сервер видеопотока вернул некорректный сетевой адрес") from exc
        if not ip.is_global:
            raise ValueError("Видеопоток ведёт во внутреннюю сеть и заблокирован для безопасности")
    return value


def sanitize_extension_headers(headers: dict[str, str], page_url: str | None = None) -> dict[str, str]:
    """Оставляет только заголовки, необходимые для повторения медиазапроса браузера."""
    result: dict[str, str] = {}
    total_length = 0
    for raw_name, raw_value in headers.items():
        safe_name = ALLOWED_HEADER_NAMES.get(str(raw_name).strip().lower())
        value = str(raw_value)
        if not safe_name or not value or "\r" in value or "\n" in value:
            continue
        if len(value) > MAX_HEADER_VALUE_LENGTH:
            raise ValueError("Данные доступа к видеопотоку слишком большие")
        total_length += len(value)
        if total_length > MAX_HEADERS_TOTAL_LENGTH:
            raise ValueError("Данные доступа к видеопотоку слишком большие")
        result[safe_name] = value

    if page_url and "Referer" not in result:
        result["Referer"] = page_url
    return result


def _friendly_stream_error(message: str) -> str:
    if sign_in_error := youtube_sign_in_error(message):
        return sign_in_error
    lowered = message.lower()
    if "drm" in lowered or "encrypted" in lowered:
        return "Поток защищён DRM и не может быть скачан"
    if "requested format is not available" in lowered:
        return "Источник не предоставил видео со звуком"
    if "403" in lowered or "forbidden" in lowered or "401" in lowered or "unauthorized" in lowered:
        return "Сервер отклонил доступ. Обновите страницу с видео и попробуйте ещё раз"
    if "404" in lowered or "not found" in lowered:
        return "Видеопоток уже недоступен. Обновите страницу и запустите видео заново"
    if any(value in lowered for value in ("timed out", "timeout", "operation too slow", "curl: (28)")):
        return "Сервер видео перестал передавать данные. Проверьте соединение и продолжите загрузку"
    if any(value in lowered for value in ("http error 429", "http error 500", "http error 502", "http error 503", "http error 504")):
        return "Сервер видео временно недоступен. Попробуйте продолжить загрузку позже"
    if any(value in lowered for value in ("tls", "ssl", "curl: (35)")):
        return "Не удалось подключиться к серверу видео. Проверьте соединение и продолжите загрузку"
    if "fragment" in lowered:
        return "Не удалось получить часть видео. Проверьте соединение и продолжите загрузку"
    if "postprocessing" in lowered or "invalid data" in lowered:
        return "Не удалось объединить видео и звук. Скачанные дорожки можно обработать повторно"
    return "Не удалось скачать поток. Запустите видео на странице и попробуйте ещё раз"


def _is_transient_stream_error(message: str) -> bool:
    lowered = message.lower()
    http_status = re.search(r"\bhttp error (\d{3})\b", lowered)
    if http_status:
        code = int(http_status[1])
        return code in {408, 429, 500, 502, 503, 504}
    if any(value in lowered for value in ("certificate verify", "certificate verification", "drm", "encrypted")):
        return False
    return any(value in lowered for value in (
        "timed out", "timeout", "operation too slow", "connection reset", "connection refused",
        "connection aborted", "connection closed", "connection lost", "remote end closed",
        "incompleteread", "incomplete read", "temporary failure", "getaddrinfo failed",
        "network is unreachable", "unable to download data: [errno 10054]",
        "curl: (6)", "curl: (7)", "curl: (18)", "curl: (28)", "curl: (35)", "curl: (52)", "curl: (55)", "curl: (56)",
    ))


def _remove_unfinished_fragments(work_stem: Path) -> None:
    """Сбрасывает незавершённые фрагменты yt-dlp в папке текущей загрузки."""
    directory = work_stem.parent
    if directory.resolve() != directory.absolute():
        return
    unfinished_name = re.compile(rf"{re.escape(work_stem.name)}\..+\.part(?:-b\d+-\d+)?-Frag[0-9]+\.part")
    removed = 0
    for path in directory.glob(f"{work_stem.name}.*.part*-Frag*.part"):
        if not unfinished_name.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        try:
            path.unlink(missing_ok=True)
            removed += 1
        except OSError:
            logger.warning("Не удалось сбросить незавершённый фрагмент перед повтором")
    if removed:
        logger.info("Запрашиваем незавершённые фрагменты Kinescope целиком: %s", removed)


def _video_quality(width: int | None, height: int | None) -> int | None:
    if type(height) is not int or height <= 0:
        return None
    return min(width, height) if type(width) is int and width > 0 else height


def probe_media_tracks(path: Path, *, timeout: float = 60) -> tuple[bool, bool, int | None]:
    """Проверяет дорожки готового контейнера и возвращает качество видео."""
    probe_name = "ffprobe.exe" if FFMPEG_DIRECTORY and (FFMPEG_DIRECTORY / "ffprobe.exe").is_file() else "ffprobe"
    probe_path = (FFMPEG_DIRECTORY / probe_name) if FFMPEG_DIRECTORY else shutil.which(probe_name)
    if not probe_path:
        raise VideoAnalysisError("Не найден FFmpeg для проверки видео и звука")

    try:
        result = subprocess.run(
            [
                str(probe_path),
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,width,height",
                "-of",
                "json",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        payload = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise VideoAnalysisError("Не удалось проверить дорожки готового видео") from exc

    streams = payload.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    has_audio = any(stream.get("codec_type") == "audio" for stream in streams)
    quality = _video_quality(video.get("width"), video.get("height")) if video is not None else None
    return video is not None, has_audio, quality


def download_extension_stream(
    stream_url: str,
    title: str,
    stream_kind: str,
    request_headers: dict[str, str],
    output_directory: Path,
    progress_callback: ProgressCallback,
    cancel_event: Event,
    *,
    height: int | None = None,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
    metadata_callback: Callable[[dict, str], None] | None = None,
    work_directory_override: Path | None = None,
    probe_timeout: float | None = None,
    duration_callback: Callable[[float], None] | None = None,
    checkpoint: DownloadCheckpoint | None = None,
    preserve_on_cancel: Event | None = None,
    file_callback: Callable[[Path], None] | None = None,
) -> Path:
    """Скачивает поток, который пользователь выбрал в локальном расширении Chrome."""
    normalized_url = normalize_extension_stream_url(stream_url)
    is_kinescope = _is_kinescope_stream_url(normalized_url)
    resumable_kinescope = is_kinescope and stream_kind == "hls" and checkpoint is not None and checkpoint.renewable_url
    versions = KinescopeVersions()
    safe_headers = sanitize_extension_headers(request_headers)
    youtube_cookies = {}
    if canonical_youtube_url(normalized_url):
        youtube_cookies = youtube_session_cookies(safe_headers.get("Cookie"))
        safe_headers = {}
        if youtube_cookies:
            logger.info("Для загрузки используется сеанс YouTube из открытой вкладки")
    selected_range = validate_time_range(start_seconds, end_seconds)
    output_directory.mkdir(parents=True, exist_ok=True)

    safe_title = sanitize_filename(title, fallback="video")
    if checkpoint is not None and (work_directory_override or height or selected_range):
        raise ValueError("Сохранённые части не подходят для других параметров загрузки")
    work_directory = (checkpoint.media_directory if checkpoint else work_directory_override) or Path(tempfile.mkdtemp(prefix="extension-video-"))
    work_directory.mkdir(parents=True, exist_ok=True)
    work_stem = work_directory / "media"
    output_template = f"{work_stem}.%(ext)s"
    destination_path: Path | None = None
    destination_identity: FileIdentity | None = None
    destination_published_by_task = False
    discard_single_track = False

    progress_tracker = YtdlpProgressTracker()
    progress_callback_lock = Lock()
    last_download_progress: float | None = None
    last_download_details: dict = {}
    video_quality: int | None = None

    def progress_hook(data: dict) -> None:
        nonlocal last_download_progress
        nonlocal last_download_details
        nonlocal video_quality
        if cancel_event.is_set():
            raise DownloadCancelled("Загрузка отменена")
        if data.get("status") in {"downloading", "finished"}:
            with progress_callback_lock:
                snapshot = progress_tracker.update(data)
                info = data.get("info_dict") or {}
                if info.get("vcodec") != "none":
                    video_quality = _video_quality(info.get("width"), info.get("height")) or video_quality
                last_download_progress = snapshot.progress
                last_download_details = {
                    "downloaded_bytes": snapshot.downloaded_bytes,
                    "total_bytes": snapshot.total_bytes,
                }
                if video_quality is not None:
                    last_download_details["video_quality"] = video_quality
                if checkpoint is not None:
                    checkpoint.update(snapshot.progress, last_download_details)
                progress_callback(
                    "downloading",
                    snapshot.progress,
                    download_progress_message(snapshot.track_kind, "Скачиваем видео"),
                    {
                        **last_download_details,
                        "speed_bytes_per_second": snapshot.speed_bytes_per_second,
                        "eta_seconds": snapshot.eta_seconds,
                    },
                )

    def postprocessor_hook(data: dict) -> None:
        if cancel_event.is_set():
            raise DownloadCancelled("Загрузка отменена")
        if data.get("postprocessor") in {"VerifySavedSource", "CaptureMetadata"}:
            return
        if data.get("status") == "started":
            progress_callback(
                "processing",
                last_download_progress,
                "Объединяем видео и аудио",
                None,
            )
        elif data.get("status") == "finished":
            progress_callback(
                "processing",
                last_download_progress,
                "Проверяем обработанный видеофайл",
                None,
            )

    def cleanup_work_directory() -> None:
        if checkpoint is not None and not succeeded and not discard_single_track and not versions.changed and (
            not cancel_event.is_set() or (preserve_on_cancel and preserve_on_cancel.is_set())
        ):
            # yt-dlp сохраняет смещение и номер фрагмента в .part/.ytdl.
            # При сетевой ошибке эти данные нужны следующей попытке.
            checkpoint.flush()
            return
        attempt = 0
        while True:
            try:
                shutil.rmtree(work_directory)
                if checkpoint is not None:
                    checkpoint.discard()
                return
            except FileNotFoundError:
                return
            except OSError:
                attempt += 1
                if attempt >= 5:
                    cleanup_directory = work_directory
                    if checkpoint is not None:
                        # Новая попытка может использовать тот же каталог сразу после
                        # освобождения блокировки. Фоновая очистка не должна его трогать.
                        cleanup_directory = checkpoint.root / f".cleanup-{uuid4().hex}"
                        try:
                            checkpoint.directory.rename(cleanup_directory)
                        except OSError:
                            logger.warning("Временная папка загрузки занята. Отложенная очистка отменена")
                            return
                    Thread(
                        target=_cleanup_directory_when_released,
                        args=(cleanup_directory,),
                        daemon=True,
                        name="extension-download-cleanup",
                    ).start()
                    return
                time.sleep(0.2 if attempt < 150 else 0.5)

    def cleanup_owned_destination(*, retry_until_removed: bool) -> None:
        if (
            not destination_published_by_task
            or destination_path is None
            or destination_identity is None
        ):
            return
        removed = _unlink_owned_file(
            destination_path,
            output_directory,
            destination_identity,
            retry_until_removed=retry_until_removed,
        )
        if not removed:
            Thread(
                target=_unlink_owned_file,
                args=(destination_path, output_directory, destination_identity),
                kwargs={"retry_until_removed": True},
                daemon=True,
                name="extension-output-cleanup",
            ).start()

    def wait_for_fragment_retry(n: int) -> float:
        if is_kinescope and not cancel_event.is_set():
            with progress_callback_lock:
                progress_callback(
                    "reconnecting",
                    last_download_progress,
                    "Восстанавливаем соединение с сервером видео",
                    {**last_download_details, "speed_bytes_per_second": None, "eta_seconds": None},
                )
        if cancel_event.wait(min(2, 0.5 * n)):
            raise DownloadCancelled("Загрузка отменена")
        return 0  # yt-dlp calls time.sleep with the returned value.

    options = {
        **YTDLP_RUNTIME_OPTIONS,
        "format": build_video_format_selector(height) if height else f"bestvideo+bestaudio/best{VIDEO_WITH_AUDIO_FILTERS}",
        "outtmpl": output_template,
        "merge_output_format": "mp4",
        "http_headers": safe_headers,
        "quiet": True,
        "noprogress": True,
        "no_warnings": True,
        "noplaylist": True,
        "windowsfilenames": True,
        "overwrites": False,
        "continuedl": True,
        "retries": 2,
        "fragment_retries": 2,
        "retry_sleep_functions": {"http": wait_for_fragment_retry, "fragment": wait_for_fragment_retry},
        "concurrent_fragment_downloads": EXTENSION_CONCURRENT_FRAGMENTS,
        "file_access_retries": 10,
        "socket_timeout": 30,
        "allow_unplayable_formats": False,
        "live_from_start": False,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
    }
    if is_kinescope:
        # Kinescope принимает тот же HLS-поток в Chrome, но на некоторых сетях
        # оставляет обычный Python TLS-клиент ждать ответа до тайм-аута.
        # Поддерживаемый yt-dlp транспорт curl_cffi повторяет сетевой профиль
        # браузера и используется только для доменов Kinescope.
        options["impersonate"] = ImpersonateTarget("chrome")
    if canonical_instagram_url(normalized_url):
        options["playlist_items"] = "1"
        options["impersonate"] = ImpersonateTarget("chrome")
    if selected_range:
        options["download_ranges"] = yt_dlp.utils.download_range_func(None, [selected_range])
        options["force_keyframes_at_cuts"] = True

    def download_tracks(safe_url: str) -> None:
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                if youtube_cookies:
                    set_youtube_session(youtube_cookies, ydl.cookiejar)
                if options.get("impersonate"):
                    _configure_windows_curl_certs(ydl)
                if is_kinescope:
                    ydl.urlopen = kinescope_range_urlopen(ydl.urlopen, strict=resumable_kinescope, versions=versions)
                    if resumable_kinescope:
                        configure_kinescope_hls_resume(ydl)
                if checkpoint is not None:
                    class VerifySavedSourcePP(PostProcessor):
                        def run(self, info):
                            try:
                                checkpoint.verify_source(info)
                            except ValueError as exc:
                                raise VideoAnalysisError(str(exc)) from exc
                            return [], info

                    ydl.add_post_processor(VerifySavedSourcePP(ydl), when="before_dl")
                if metadata_callback is not None or duration_callback is not None:
                    from app.services.instagram_details import now_iso
                    from app.services.instagram_extractor import DetailedInstagramIE

                    class CaptureMetadataPP(PostProcessor):
                        def run(self, info):
                            if cancel_event.is_set():
                                raise DownloadCancelled("Загрузка отменена")
                            observed_at = now_iso()
                            try:
                                if duration_callback is not None and type(info.get("duration")) in {int, float}:
                                    duration_callback(float(info["duration"]))
                                if metadata_callback is not None:
                                    metadata_callback(info, observed_at)
                            except DownloadCancelled:
                                raise
                            except Exception:
                                logger.exception("Не удалось сохранить необязательные сведения Instagram")
                                progress_callback("details", None, "Часть сведений Instagram недоступна",
                                                  {"details_warning": "Не удалось обработать сведения Instagram"})
                            return [], info

                    if metadata_callback is not None and canonical_instagram_url(safe_url):
                        ydl.add_info_extractor(DetailedInstagramIE())
                    ydl.add_post_processor(CaptureMetadataPP(ydl), when="pre_process")
                ydl.extract_info(safe_url, download=True)
        except Exception as exc:
            if cancel_event.is_set():
                raise DownloadCancelled("Загрузка отменена") from exc
            if not versions.changed:
                if isinstance(exc, (DownloadCancelled, VideoAnalysisError, yt_dlp.utils.DownloadError)):
                    raise
                raise VideoAnalysisError("Не удалось скачать или обработать видеопоток") from exc
            logger.exception("Объект Kinescope изменился при загрузке")
        # Параллельный запрос мог первым сообщить об обрыве. Не продолжаем
        # сборку после смены объекта независимо от порядка завершения запросов.
        if versions.changed:
            raise VideoAnalysisError(
                "Kinescope изменил файл во время загрузки. Откройте страницу ролика и начните загрузку заново"
            )

    def perform_download() -> Path:
        nonlocal destination_identity
        nonlocal destination_path
        nonlocal destination_published_by_task
        nonlocal discard_single_track
        nonlocal video_quality
        progress_message = "Подключаемся к прямому эфиру" if stream_kind == "hls" else "Подключаемся к видеопотоку"
        saved = checkpoint.load_progress() if checkpoint is not None and checkpoint.has_data() else {}
        video_quality = saved.get("video_quality")
        progress_callback(
            "preparing", saved.get("progress"),
            "Продолжаем загрузку с сохранённого места" if saved else progress_message,
            saved or None,
        )
        for dns_delay in (1, 3, None):
            if cancel_event.is_set():
                raise DownloadCancelled("Загрузка отменена")
            try:
                safe_url = validate_public_media_url(normalized_url)
                break
            except MediaDnsError:
                # Instagram already retries DNS in its separate worker.
                if dns_delay is None or checkpoint is None:
                    raise
            progress_callback("reconnecting", saved.get("progress"),
                              "Восстанавливаем соединение с сервером видео", saved or None)
            if cancel_event.wait(dns_delay):
                raise DownloadCancelled("Загрузка отменена")

        for delay in (*STREAM_RETRY_DELAYS, None):
            if cancel_event.is_set():
                raise DownloadCancelled("Загрузка отменена")
            try:
                download_tracks(safe_url)
                break
            except yt_dlp.utils.DownloadError as exc:
                if cancel_event.is_set():
                    raise DownloadCancelled("Загрузка отменена") from exc
                error_message = str(exc)
                if delay is None or not _is_transient_stream_error(error_message):
                    discard_single_track = "requested format is not available" in error_message.lower()
                    raise VideoAnalysisError(_friendly_stream_error(error_message)) from exc
                restart_fragments = resumable_kinescope and is_fragment_timeout(error_message)
                logger.warning("Сетевой сбой при загрузке потока, повтор через %s сек\n%s",
                               delay, traceback.format_exc())
            # On Windows the dropped yt-dlp traceback can still own the partial file.
            gc.collect()
            progress_callback(
                "reconnecting", last_download_progress if last_download_progress is not None else saved.get("progress"),
                "Восстанавливаем соединение с сервером видео", last_download_details or saved or None,
            )
            if cancel_event.wait(delay):
                raise DownloadCancelled("Загрузка отменена")
            if restart_fragments:
                # CDN Kinescope может зависнуть на остатке фрагмента и отдать его целиком.
                # К этому моменту потоки предыдущей попытки уже закрыли свои файлы.
                _remove_unfinished_fragments(work_stem)

        if cancel_event.is_set():
            raise DownloadCancelled("Загрузка отменена")

        candidates = sorted(finished_downloads(work_stem), key=lambda path: path.stat().st_mtime, reverse=True)
        if not candidates:
            raise VideoAnalysisError("Загрузка завершилась, но итоговый файл не найден")

        final_path: Path | None = None
        for candidate in candidates:
            if cancel_event.is_set():
                raise DownloadCancelled("Загрузка отменена")
            try:
                has_video, has_audio, measured_quality = (
                    probe_media_tracks(candidate, timeout=probe_timeout) if probe_timeout is not None else probe_media_tracks(candidate)
                )
            except VideoAnalysisError:
                continue
            if has_video and has_audio:
                final_path = candidate
                video_quality = measured_quality or video_quality
                break
            discard_single_track = len(candidates) == 1 and has_video != has_audio
        if final_path is None:
            raise VideoAnalysisError("Источник не предоставил видео со звуком")

        progress_callback("saving", None, "Сохраняем готовый файл",
                          {"video_quality": video_quality} if video_quality is not None else None)
        if cancel_event.is_set():
            raise DownloadCancelled("Загрузка отменена")
        try:
            with publish_outputs(output_directory, safe_title, {final_path.suffix or ".mp4": final_path}) as paths:
                destination_path = paths[0]
                destination_identity = _file_identity(destination_path)
                if file_callback is not None:
                    file_callback(destination_path)
        except OSError as exc:
            raise VideoAnalysisError("Не удалось сохранить файл. Проверьте свободное место и доступ к папке") from exc
        destination_published_by_task = True
        if cancel_event.is_set():
            raise DownloadCancelled("Загрузка отменена")
        progress_callback("completed", 100, "Видео сохранено", None)
        if cancel_event.is_set():
            raise DownloadCancelled("Загрузка отменена")
        return destination_path.resolve()

    cancelled = False
    succeeded = False
    failure: VideoAnalysisError | None = None
    result_path: Path | None = None
    try:
        try:
            result_path = perform_download()
            succeeded = True
        except DownloadCancelled:
            # Не протаскиваем traceback yt-dlp в finally. Иначе его HLS-контекст
            # продолжает держать открытым основной .part-файл на Windows.
            cancelled = True
            succeeded = bool(destination_published_by_task and preserve_on_cancel is not None
                             and preserve_on_cancel.is_set())
        except VideoAnalysisError as exc:
            # Traceback yt-dlp содержит HLS-контекст с открытым .part-файлом.
            # Сначала записываем полную причину, затем освобождаем контекст,
            # чтобы следующая попытка на Windows могла дописать и переименовать файл.
            logger.error("Загрузка потока не завершена\n%s", traceback.format_exc())
            failure = VideoAnalysisError(str(exc))
    finally:
        if cancelled or failure is not None:
            gc.collect()
        try:
            # При штатной остановке после публикации оставляем готовое видео.
            preserve_published = (destination_published_by_task and preserve_on_cancel is not None
                                  and preserve_on_cancel.is_set())
            should_remove_destination = cancel_event.is_set() or not succeeded
            if should_remove_destination and not preserve_published:
                cleanup_owned_destination(retry_until_removed=cancel_event.is_set())
        finally:
            cleanup_work_directory()

    if cancelled:
        if preserve_on_cancel is not None and preserve_on_cancel.is_set() and destination_published_by_task:
            return destination_path.resolve()
        raise DownloadCancelled("Загрузка отменена")
    if failure is not None:
        raise failure
    if cancel_event.is_set():
        if preserve_on_cancel is not None and preserve_on_cancel.is_set() and destination_published_by_task:
            return destination_path.resolve()
        # Отмена могла прийти уже во время удаления рабочей папки, после
        # предыдущей проверки destination. В этом случае итоговый файл всё
        # ещё принадлежит этой задаче и должен быть удалён до статуса cancelled.
        cleanup_owned_destination(retry_until_removed=True)
        raise DownloadCancelled("Загрузка отменена")
    if result_path is None:
        raise VideoAnalysisError("Загрузка завершилась без итогового файла")
    return result_path
