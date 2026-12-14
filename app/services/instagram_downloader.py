from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from threading import Event

from app.models.instagram_details import BrowserInstagramDetails, InstagramDetails, InstagramParameters, InstagramTextOptions
from app.services.downloader import DownloadCancelled, FFMPEG_DIRECTORY, ProgressCallback, VideoAnalysisError
from app.services.file_manager import publish_outputs
from app.services.instagram import canonical_instagram_url
from app.services.instagram_details import atomic_text, build_source, merge_browser_details, now_iso
from app.services.instagram_process import (
    OwnedProcessJob, bounded_instagram_download as download_extension_stream,
    cleanup_owned_directory, download_cover, stop_owned_process,
)
from app.services.instagram_state import (
    bundle_files, find_bundle, record_file, reserve_bundle, safe_bundle_file, save_state, verify_resume,
)
from app.services.transcriber import TranscriptionError, detect_instagram_language, transcribe_local_file

logger = logging.getLogger(__name__)


class InstagramDownloadError(VideoAnalysisError):
    def __init__(self, message: str, files: list[Path], folder: Path) -> None:
        super().__init__(message)
        self.files = files
        self.folder = folder


def _executable(name: str):
    if FFMPEG_DIRECTORY:
        for candidate in (FFMPEG_DIRECTORY / f"{name}.exe", FFMPEG_DIRECTORY / name):
            if candidate.is_file():
                return str(candidate)
    result = shutil.which(name)
    if not result:
        raise VideoAnalysisError("Не найден FFmpeg. Выполните проверку компонентов через install.bat")
    return result


def _media_command(arguments: list[str], cancel: Event, seconds: float, *, capture=False) -> str:
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            arguments, stdin=subprocess.DEVNULL, stdout=output if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        job = None
        try:
            job = OwnedProcessJob(process)
            deadline = time.monotonic() + seconds
            while process.poll() is None:
                if cancel.wait(0.1):
                    raise DownloadCancelled("Загрузка отменена")
                if time.monotonic() >= deadline:
                    raise VideoAnalysisError("Истекло время обработки медиа. Процесс остановлен; готовые файлы сохранены")
            if cancel.is_set():
                raise DownloadCancelled("Загрузка отменена")
            if process.returncode:
                raise VideoAnalysisError("Не удалось обработать медиафайл")
            output.seek(0)
            return output.read(1024 * 1024).decode("utf-8", errors="replace") if capture else ""
        finally:
            stop_owned_process(process, job)


def probe_saved_media(path: Path, cancel: Event) -> dict:
    result = json.loads(_media_command([
        _executable("ffprobe"), "-v", "error", "-show_entries",
        "format=duration,size:stream=codec_type,codec_name,width,height,avg_frame_rate", "-of", "json", str(path),
    ], cancel, 20, capture=True))
    streams = result.get("streams") or []
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), {})
    audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), {})
    try:
        numerator, denominator = video.get("avg_frame_rate", "0/1").split("/")
        fps = round(float(numerator) / float(denominator), 6)
    except (ValueError, ZeroDivisionError):
        fps = None
    return {
        "duration_seconds": float(result.get("format", {}).get("duration") or 0),
        "size_bytes": path.stat().st_size, "width": video.get("width"), "height": video.get("height"),
        "fps": fps, "has_video": bool(video), "has_audio": bool(audio),
        "video_codec": video.get("codec_name"), "audio_codec": audio.get("codec_name"), "probe_observed_at": now_iso(),
    }


def extract_instagram_audio(video: Path, destination: Path, cancel_event: Event) -> Path:
    duration = float(probe_saved_media(video, cancel_event)["duration_seconds"])
    staging = Path(tempfile.mkdtemp(prefix=".instagram-worker-", dir=destination.parent))
    audio = staging / "Аудио.m4a"
    try:
        _media_command([
            _executable("ffmpeg"), "-nostdin", "-v", "error", "-n", "-i", str(video),
            "-vn", "-c:a", "aac", "-b:a", "192k", str(audio),
        ], cancel_event, min(1800, max(120, 4 * duration)))
        if not audio.is_file() or not audio.stat().st_size:
            raise VideoAnalysisError("Не удалось сохранить аудио. Видео осталось в его папке")
        destination.touch(exist_ok=False)
        try:
            os.replace(audio, destination)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return destination.resolve()
    finally:
        cleanup_owned_directory(staging, destination.parent)


def _download_instagram_media_bundle(
    page_url: str, title: str, request_headers: dict[str, str], output_directory: Path,
    progress_callback: ProgressCallback, cancel_event: Event, *,
    include_transcription: bool = False, include_details: bool = False, media_url: str | None = None,
    height: int | None = None, start_seconds: float | None = None, end_seconds: float | None = None,
    transcription_options: dict | None = None, bundle_id: str | None = None,
    browser_details: BrowserInstagramDetails | None = None,
) -> list[Path]:
    source_url = canonical_instagram_url(page_url)
    if not source_url:
        raise VideoAnalysisError("Откройте отдельный ролик Instagram и повторите скачивание")
    parameters = InstagramParameters(
        include_details=include_details, include_transcription=include_transcription,
        height=height, start_seconds=start_seconds, end_seconds=end_seconds,
        transcription_options=transcription_options or {},
    )
    if bundle_id is None:
        folder, state = reserve_bundle(output_directory, source_url, parameters)
        initial_names = set()
    else:
        folder, state = find_bundle(output_directory, bundle_id)
        if state.canonical_url != source_url or state.parameters != parameters:
            raise VideoAnalysisError("Параметры возобновления не совпадают с сохранённой сборкой")
        verify_resume(folder, state)
        initial_names = {path.name for path in folder.iterdir()} if state.files else set()
    previous_state = state.model_copy(deep=True)
    owned: dict[Path, tuple[int, int]] = {}
    shortcode = state.shortcode

    def remember(path):
        if path.name not in initial_names and path.is_file():
            stat = path.stat()
            owned[path.resolve()] = (stat.st_dev, stat.st_ino)

    def checkpoint(*, card=True):
        save_state(folder, state, write_card=card)
        remember(folder / "Состояние.md")
        remember(folder / "Ролик.md")

    def progress(stage, percent, message, details=None):
        if stage == "completed":
            stage, percent = "saving", None
        if details:
            warning = details.get("details_warning")
            if warning and warning not in state.warnings:
                state.warnings.append(warning)
            if details.get("detected_language"):
                state.language_detection["transcription_language"] = details["detected_language"]
        progress_callback(stage, percent, message, details)

    def capture(raw):
        received = InstagramDetails.model_validate(raw)
        if received.shortcode != shortcode or received.canonical_url != source_url:
            raise ValueError("Данные относятся к другому ролику")
        state.details = received
        state.dates["Получение сведений Instagram"] = now_iso()
        checkpoint(card=False)

    def get_role(role):
        return [safe_bundle_file(folder, item.name) for item in state.files if item.role == role]

    checkpoint(card=False)
    if include_transcription and state.stages.get("video") == "completed" and get_role("video"):
        # После сохранения медиа повтор обработки не обращается к Instagram,
        # в том числе за ранее недоступной обложкой.
        return bundle_files(folder, state)
    try:
        if cancel_event.is_set():
            raise DownloadCancelled("Загрузка отменена")
        if browser_details is not None and include_details:
            state.details = merge_browser_details(state.details, browser_details)
        videos = get_role("video")
        if state.stages.get("video") == "completed" and videos:
            video = videos[0]
            progress("preparing", None, "Используем сохранённое видео этой сборки")
        else:
            video_options = {}
            if height is not None:
                video_options["height"] = height
            if start_seconds is not None:
                video_options.update(start_seconds=start_seconds, end_seconds=end_seconds)
            if include_details:
                video_options["metadata_callback"] = capture
            try:
                video = download_extension_stream(
                    source_url, "Видео", "video", request_headers, folder, progress, cancel_event, **video_options,
                )
            except VideoAnalysisError as exc:
                if not media_url or cancel_event.is_set() or "drm" in str(exc).lower():
                    raise
                progress("preparing", None, "Скачиваем ролик из открытой страницы")
                media_headers = {key: value for key, value in request_headers.items() if key.lower() in {"referer", "user-agent"}}
                fallback_options = {key: value for key, value in video_options.items() if key != "metadata_callback"}
                video = download_extension_stream(
                    media_url, "Видео", "video", media_headers, folder, progress, cancel_event, **fallback_options,
                )
            remember(video)
            record_file(state, folder, video, "video")
            state.stages["video"] = "completed"
            state.dates["Скачивание видео завершено"] = now_iso()
            source = folder / "Источник.md"
            if source.exists():
                if not any(item.name == source.name and item.role == "source" for item in state.files):
                    raise ValueError("Файл источника уже существует вне сборки. Файл сохранён без замены")
            else:
                atomic_text(source, build_source(state.details))
            remember(source)
            record_file(state, folder, source, "source")
            checkpoint()
            try:
                state.media = probe_saved_media(video, cancel_event)
            except DownloadCancelled:
                raise
            except Exception:
                logger.exception("Не удалось получить расширенные характеристики сохранённого видео")
                state.warnings.append("Подробные характеристики файла недоступны; дорожки проверены загрузчиком")
        if include_details:
            progress("details", None, "Сохраняем доступные сведения Instagram")
            if browser_details is not None:
                state.details = merge_browser_details(state.details, browser_details)
            received = any(field.status == "available" for field in state.details.fields.values())
            complete = all(field.status in {"available", "absent"} for field in state.details.fields.values())
            state.details_status = ("available" if complete else "limited") if received else "error"
            if not received and "Источник не передал подробные сведения" not in state.warnings:
                state.warnings.append("Источник не передал подробные сведения")
            state.stages["details"] = "completed" if received else "unavailable"
            checkpoint()
            if state.stages.get("cover") != "completed" or not get_role("cover"):
                cover = state.details.fields["cover_url"]
                if cover.status == "available":
                    progress("cover", None, "Сохраняем обложку ролика")
                    try:
                        path = download_cover(str(cover.value), folder, cancel_event)
                        remember(path)
                        record_file(state, folder, path, "cover")
                        state.stages["cover"] = "completed"
                        state.dates["Скачивание обложки завершено"] = now_iso()
                    except DownloadCancelled:
                        raise
                    except Exception:
                        logger.exception("Не удалось сохранить обложку Instagram")
                        state.stages["cover"] = "unavailable"
                        state.details_status = "limited"
                        state.warnings.append("Обложка не получена: источник недоступен или срок запроса истёк")
                else:
                    state.stages["cover"] = "unavailable"
            checkpoint()
        if cancel_event.is_set():
            raise DownloadCancelled("Загрузка отменена")
        state.stages["bundle"] = "media_ready" if include_transcription else "completed"
        state.errors = []
        checkpoint()
        return bundle_files(folder, state)
    except DownloadCancelled:
        deadline = time.monotonic() + 30
        remaining = []
        for path, identity in owned.items():
            while path.exists():
                try:
                    stat = path.stat()
                    if (stat.st_dev, stat.st_ino) != identity:
                        break
                    path.unlink()
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        remaining.append(path)
                        break
                    time.sleep(0.1)
        if initial_names:
            state = previous_state
            state.stages["attempt"] = "cancelled"
            save_state(folder, state)
        else:
            try:
                folder.rmdir()
            except OSError:
                pass
        if remaining:
            raise InstagramDownloadError("Очистка остановлена по сроку. Остались файлы собственной попытки", remaining, folder)
        raise
    except Exception as exc:
        logger.exception("Ошибка комплекта Instagram")
        explanation = str(exc) if isinstance(exc, (VideoAnalysisError, TranscriptionError, ValueError)) else "Не удалось обработать ролик. Проверьте свободное место и повторите загрузку"
        state.errors = [explanation]
        state.stages["bundle"] = "partial" if get_role("video") else "failed"
        try:
            checkpoint()
        except Exception:
            logger.exception("Не удалось сохранить состояние частичной сборки Instagram")
            try:
                checkpoint(card=False)
            except Exception:
                logger.exception("Не удалось сохранить даже состояние без карточки")
        files = bundle_files(folder, state)
        if get_role("video"):
            explanation += ". Уже сохранённые файлы доступны в папке ролика"
        raise InstagramDownloadError(explanation, files, folder) from exc


def transcribe_saved_instagram_bundle(
    output_directory: Path, bundle_id: str, progress_callback: ProgressCallback, cancel_event: Event,
    *, transcription_options: dict | None = None, reuse_existing: bool = True,
) -> list[Path]:
    """Работает только с сохранёнными медиа. URL и данные входа не нужны."""
    folder, state = find_bundle(output_directory, bundle_id)
    verify_resume(folder, state)
    video_record = next((item for item in state.files if item.role == "video"), None)
    if state.stages.get("video") != "completed" or video_record is None:
        raise TranscriptionError("Сначала полностью скачайте видео со звуком")
    video = safe_bundle_file(folder, video_record.name)
    previous_state = state.model_copy(deep=True)
    initial_names = {path.name for path in folder.iterdir()}
    owned: dict[Path, tuple[int, int]] = {}
    parameters = state.parameters.model_copy(deep=True)
    parameters.include_transcription = True
    if transcription_options is not None:
        parameters.transcription_options = InstagramTextOptions(**transcription_options)
    include_details = parameters.include_details
    source_url, shortcode = state.canonical_url, state.shortcode
    start_seconds = parameters.start_seconds

    def get_role(role):
        return [safe_bundle_file(folder, item.name) for item in state.files if item.role == role]

    def remember(path):
        if path.name not in initial_names and path.is_file():
            stat = path.stat()
            owned[path.resolve()] = (stat.st_dev, stat.st_ino)

    def checkpoint():
        save_state(folder, state)

    def progress(stage, percent, message, details=None):
        if stage == "completed":
            stage, percent = "saving", None
        if details and details.get("detected_language"):
            state.language_detection["transcription_language"] = details["detected_language"]
        progress_callback(stage, percent, message, details)

    try:
        if cancel_event.is_set():
            raise DownloadCancelled("Транскрибация отменена")
        if transcription_options is not None:
            state.stages["local_transcription"] = "pending"
            state.language_detection["transcription_options"] = parameters.transcription_options.model_dump(mode="json")
            checkpoint()
        progress("media_ready", None, "Видео сохранено. Создаём текст из локального файла")
        audios = get_role("audio")
        if state.stages.get("audio") == "completed" and audios:
            audio = audios[0]
        else:
            progress("preparing_audio", None, "Сохраняем отдельный аудиофайл")
            audio = extract_instagram_audio(video, folder / "Аудио.m4a", cancel_event)
            remember(audio)
            record_file(state, folder, audio, "audio")
            state.stages["audio"] = "completed"
            state.dates["Сохранение аудио завершено"] = now_iso()
            checkpoint()
        selected = parameters.transcription_options.model_dump()
        formats = tuple(selected["formats"])
        if include_details and "md" not in formats:
            formats = ("md", *formats)
        saved_transcripts = {path.suffix.lower().lstrip(".") for path in get_role("transcript")} if reuse_existing else set()
        missing_formats = tuple(ext for ext in formats if ext not in saved_transcripts)
        if missing_formats:
            if reuse_existing and any(item.role == "transcript" and item.user_edited for item in state.files):
                raise TranscriptionError("Текст изменён пользователем. Сохранённый текст оставлен; недостающие форматы требуют отдельного решения")
            selected["formats"] = missing_formats
            if selected["language"] == "auto":
                progress("detecting_language", None, "Определяем язык речи локально")
                detection = detect_instagram_language(audio, progress, cancel_event)
                state.language_detection = detection
                if detection.get("language") == "ru" and detection.get("confirmed"):
                    selected["language"] = "ru"
                else:
                    selected["engine"] = "whisper"
                    selected["language"] = "auto"
                state.language_detection["selected_engine"] = selected["engine"]
                checkpoint()
            else:
                state.language_detection = {
                    "language": selected["language"], "source": "Выбор пользователя",
                    "selected_engine": selected["engine"], "observed_at": now_iso(),
                }
            selected["inference_queue_timeout"] = 600
            state.language_detection["transcription_options"] = parameters.transcription_options.model_dump(mode="json")
            text_staging = Path(tempfile.mkdtemp(prefix=".instagram-worker-", dir=folder))
            try:
                transcripts = transcribe_local_file(
                    audio, f"Ролик Instagram {shortcode}.m4a", text_staging, progress, cancel_event,
                    source_url=source_url, timestamp_offset=start_seconds or 0.0, **selected,
                )
                if not transcripts:
                    raise TranscriptionError("Не удалось сохранить запрошенную транскрибацию")
                if {path.suffix.lstrip(".").lower() for path in transcripts} != set(missing_formats):
                    raise TranscriptionError("Распознавание не сохранило все запрошенные форматы текста")
                for path in transcripts:
                    if path.resolve().parent != text_staging.resolve() or not path.is_file() or not path.stat().st_size:
                        raise TranscriptionError("Распознавание не создало непустой файл текста")
                outputs = {path.suffix.lower(): path for path in transcripts}
                if len(outputs) != len(transcripts):
                    raise TranscriptionError("Распознавание вернуло повторяющиеся форматы текста")
                updated = state.model_copy(deep=True)
                with publish_outputs(folder, transcripts[0].stem, outputs) as destinations:
                    for destination in destinations:
                        remember(destination)
                        record_file(updated, folder, destination, "transcript")
                state.files = updated.files
            finally:
                cleanup_owned_directory(text_staging, folder)
        state.stages["transcript"] = "completed"
        state.dates.setdefault("Транскрибация завершена", now_iso())
        checkpoint()
        if cancel_event.is_set():
            raise DownloadCancelled("Транскрибация отменена")
        state.stages["bundle"] = "completed"
        if transcription_options is not None:
            state.stages["local_transcription"] = "completed"
        state.errors = []
        checkpoint()
        return bundle_files(folder, state)
    except DownloadCancelled:
        deadline = time.monotonic() + 30
        for path, identity in owned.items():
            while path.exists():
                try:
                    stat = path.stat()
                    if (stat.st_dev, stat.st_ino) != identity:
                        break
                    path.unlink()
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise InstagramDownloadError("Не удалось очистить файлы отменённой транскрибации", bundle_files(folder, state), folder)
                    time.sleep(.1)
        previous_state.stages["attempt"] = "cancelled"
        save_state(folder, previous_state)
        raise
    except Exception as exc:
        logger.exception("Ошибка локальной транскрибации сохранённого ролика Instagram")
        explanation = str(exc) if isinstance(exc, (VideoAnalysisError, TranscriptionError, ValueError)) else "Не удалось создать транскрибацию"
        state.errors = [explanation]
        state.stages["bundle"] = "partial"
        if transcription_options is not None:
            state.stages["local_transcription"] = "failed"
        save_state(folder, state)
        raise InstagramDownloadError(explanation + ". Уже сохранённые файлы доступны в папке ролика", bundle_files(folder, state), folder) from exc


def download_instagram_bundle(
    page_url: str, title: str, request_headers: dict[str, str], output_directory: Path,
    progress_callback: ProgressCallback, cancel_event: Event, *,
    include_transcription: bool = False, include_details: bool = False, media_url: str | None = None,
    height: int | None = None, start_seconds: float | None = None, end_seconds: float | None = None,
    transcription_options: dict | None = None, bundle_id: str | None = None,
    browser_details: BrowserInstagramDetails | None = None,
) -> list[Path]:
    """Одинаковое скачивание для обоих вариантов, затем отдельная локальная обработка."""
    files = _download_instagram_media_bundle(
        page_url, title, request_headers, output_directory, progress_callback, cancel_event,
        include_transcription=include_transcription, include_details=include_details, media_url=media_url,
        height=height, start_seconds=start_seconds, end_seconds=end_seconds,
        transcription_options=transcription_options, bundle_id=bundle_id, browser_details=browser_details,
    )
    if not include_transcription:
        return files
    _, state = find_bundle(output_directory, files[0].parent.name.rsplit(" ", 1)[-1])
    return transcribe_saved_instagram_bundle(output_directory, state.bundle_id, progress_callback, cancel_event)
