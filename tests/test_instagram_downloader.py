import time
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.downloader import DownloadCancelled
from app.services.instagram import canonical_instagram_url
from app.services.instagram_downloader import InstagramDownloadError, download_instagram_bundle
from app.services.task_manager import TaskManager
from app.services.transcriber import TranscriptionError


@pytest.mark.parametrize("path", ["reel/ABC_123-", "test.actor/reel/ABC_123-", "reels/ABC_123-"])
def test_instagram_permalink_identifies_one_video(path):
    assert canonical_instagram_url(f"https://www.instagram.com/{path}/?igsh=tracking") == "https://www.instagram.com/reel/ABC_123-/"


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/test.actor/reels/", "https://www.instagram.com/reels/audio/123/",
    "https://instagram.com.evil.test/reel/ABC/", "https://user:pass@instagram.com/reel/ABC/",
    "file://instagram.com/reel/ABC/", "https://www.instagram.com/reel/../",
])
def test_instagram_rejects_profiles_audio_and_untrusted_urls(url):
    assert canonical_instagram_url(url) is None


def _fake_download(url, title, kind, headers, folder, progress, cancel, **options):
    assert url.startswith("https://www.instagram.com/reel/")
    result = folder / "Видео.mp4"
    result.write_bytes(url.encode())
    progress("completed", 100, "Видео сохранено")
    return result.resolve()


def _fake_audio(video, destination, cancel):
    destination.write_bytes(video.read_bytes())
    return destination.resolve()


def _fake_transcription(audio, name, folder, progress, cancel, **options):
    assert options["formats"] == ("md",)
    assert options["engine"] == "hybrid"
    assert options["source_url"].startswith("https://www.instagram.com/reel/")
    if cancel.is_set():
        raise DownloadCancelled("Отменено")
    progress("transcribing", 50, "Распознаём речь")
    files = [folder / "Транскрибация.md"]
    for path in files:
        path.write_text(audio.read_text(), encoding="utf-8")
    return files


@pytest.fixture
def fake_media(monkeypatch):
    monkeypatch.setattr("app.services.instagram_downloader.download_extension_stream", _fake_download)
    monkeypatch.setattr("app.services.instagram_downloader.extract_instagram_audio", _fake_audio)
    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", _fake_transcription)
    monkeypatch.setattr("app.services.instagram_downloader.probe_saved_media", lambda *a: {"duration_seconds": 10, "has_video": True, "has_audio": True})
    monkeypatch.setattr("app.services.instagram_downloader.detect_instagram_language", lambda *a: {"language": "ru", "confirmed": True})


@pytest.mark.parametrize("transcribe,expected", [(False, {".mp4", ".md"}), (True, {".mp4", ".m4a", ".md"})])
def test_instagram_bundle_contains_requested_files_in_one_portable_folder(fake_media, tmp_path, transcribe, expected):
    updates = []
    files = download_instagram_bundle("https://www.instagram.com/reel/ABC_123/", "Instagram", {},
                                     tmp_path, lambda *args: updates.append(args), Event(),
                                     include_transcription=transcribe)
    assert {path.suffix for path in files} == expected
    assert len({path.parent for path in files}) == 1
    assert files[0].parent.name.startswith("Ролик Instagram ABC_123 ")
    assert "https://www.instagram.com/reel/ABC_123/" in (files[0].parent / "Источник.md").read_text(encoding="utf-8")
    assert (files[0].parent / "Состояние.md").is_file()
    assert all(update[0] != "completed" for update in updates)


def _wait(manager, task, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if task.status in {"completed", "failed", "cancelled"}:
            return
        time.sleep(0.01)
    raise AssertionError("Задача не завершилась")


def test_four_tabs_create_four_isolated_bundles_and_idempotent_tasks(fake_media, tmp_path):
    manager = TaskManager(tmp_path)
    tasks = [manager.create_extension_download(
        f"https://www.instagram.com/reel/Video_{index}/", title="Instagram", stream_kind="video",
        request_headers={}, client_request_id=f"instagram-tab-{index}", include_transcription=True,
    ) for index in range(4)]
    for index, task in enumerate(tasks):
        _wait(manager, task)
        assert task.status == "completed"
        assert len(task.files) == 5
        assert task.files[0].read_text() == f"https://www.instagram.com/reel/Video_{index}/"
        assert task.transcript_path.read_text(encoding="utf-8") == task.files[0].read_text()
        assert task.file_roles[task.transcript_path] == "transcript"
        assert task.progress == 100
        repeated = manager.create_extension_download(
            f"https://www.instagram.com/reel/Video_{index}/", title="Instagram", stream_kind="video",
            request_headers={}, client_request_id=f"instagram-tab-{index}", include_transcription=True)
        assert repeated.task_id == task.task_id
    assert len({task.output_folder for task in tasks}) == 4
    assert len(list(tmp_path.glob("Ролик Instagram *"))) == 4


def test_repeated_reel_never_overwrites_older_bundle(fake_media, tmp_path):
    first = download_instagram_bundle("https://www.instagram.com/reel/Same/", "Instagram", {}, tmp_path, lambda *a: None, Event())
    second = download_instagram_bundle("https://www.instagram.com/reel/Same/", "Instagram", {}, tmp_path, lambda *a: None, Event())
    assert first[0] != second[0]
    assert first[0].is_file() and second[0].is_file()


def test_transcription_failure_preserves_downloaded_video_and_audio(fake_media, monkeypatch, tmp_path):
    def fail(*a, **k):
        raise TranscriptionError("В аудиодорожке не удалось обнаружить распознаваемую речь")
    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", fail)
    manager = TaskManager(tmp_path)
    task = manager.create_extension_download("https://www.instagram.com/reel/NoSpeech/", title="Instagram",
                                            stream_kind="video", request_headers={}, include_transcription=True)
    _wait(manager, task)
    assert task.status == "failed"
    assert len(task.files) == 4
    assert task.files[0].is_file()
    assert any(path.suffix == ".m4a" for path in task.files)
    assert "сохранённые файлы" in task.error


def test_cancel_during_transcription_preserves_downloaded_media(fake_media, monkeypatch, tmp_path):
    entered = Event()
    def wait_and_cancel(audio, name, folder, progress, cancel, **options):
        (folder / "Ролик Instagram Cancel - транскрибация.md").write_text("partial", encoding="utf-8")
        entered.set()
        assert cancel.wait(2)
        raise DownloadCancelled("Отменено")
    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", wait_and_cancel)
    untouched = tmp_path / "Мой файл.mp4"
    untouched.write_bytes(b"keep")
    manager = TaskManager(tmp_path)
    task = manager.create_extension_download("https://www.instagram.com/reel/Cancel/", title="Instagram",
                                            stream_kind="video", request_headers={}, include_transcription=True)
    assert entered.wait(2)
    manager.cancel(task.task_id)
    _wait(manager, task)
    assert task.status == "cancelled"
    assert (task.output_folder / "Видео.mp4").is_file()
    assert (task.output_folder / "Источник.md").is_file()
    assert not any("транскрибация" in path.name.lower() for path in task.output_folder.iterdir())
    assert manager.remove_terminal(task.task_id)
    assert (task.output_folder / "Видео.mp4").is_file()
    assert untouched.read_bytes() == b"keep"


def test_completed_bundle_cancel_removes_its_folder(fake_media, tmp_path):
    manager = TaskManager(tmp_path)
    task = manager.create_extension_download("https://www.instagram.com/reel/CancelReady/", title="Instagram",
                                            stream_kind="video", request_headers={}, include_transcription=True)
    _wait(manager, task)
    folder = task.output_folder
    manager.cancel(task.task_id)
    assert task.cleanup_complete.wait(2)
    assert task.status == "cancelled"
    assert not folder.exists()


def test_extension_cancel_during_transcription_removes_downloaded_bundle(fake_media, monkeypatch, tmp_path):
    entered = Event()

    def wait_and_cancel(audio, name, folder, progress, cancel, **options):
        entered.set()
        assert cancel.wait(3)
        raise DownloadCancelled("Отменено")

    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", wait_and_cancel)
    manager = TaskManager(tmp_path)
    task = manager.create_extension_download("https://www.instagram.com/reel/CancelDownload/", title="Instagram",
                                            stream_kind="video", request_headers={}, include_transcription=True,
                                            include_details=True, client_request_id="instagram-cancel-download")
    assert entered.wait(3)
    folder = task.output_folder
    assert (folder / "Видео.mp4").is_file()
    assert manager.extension_request_state(task.task_id, cancel=True)["state"] == "cancelling"
    _wait(manager, task)
    assert task.status == "cancelled"
    assert not folder.exists()


def test_extension_api_binds_cdn_to_instagram_permalink(monkeypatch):
    captured = {}
    from app.services.task_manager import TaskRecord
    monkeypatch.setattr("app.api.extension.validate_public_media_url", lambda url: url)
    def create(url, **options):
        captured.update(url=url, **options)
        return TaskRecord(task_id="instagram-task")
    monkeypatch.setattr("app.api.extension.task_manager.create_extension_download", create)
    response = TestClient(app).post("/api/extension/download", headers={"X-StreamDock-Extension": "1"}, json={
        "stream_url": "https://scontent.cdninstagram.com/video.mp4?bytestart=100&byteend=200",
        "page_url": "https://www.instagram.com/test.actor/reel/Video_1/?igsh=tracking",
        "include_transcription": True,
    })
    assert response.status_code == 202
    assert captured["url"] == "https://www.instagram.com/reel/Video_1/"
    assert captured["include_transcription"] is True


def test_extension_api_rejects_transcription_for_other_sites(monkeypatch):
    monkeypatch.setattr("app.api.extension.validate_public_media_url", lambda url: url)
    response = TestClient(app).post("/api/extension/download", headers={"X-StreamDock-Extension": "1"}, json={
        "stream_url": "https://media.example/video.mp4", "include_transcription": True,
    })
    assert response.status_code == 422


def test_extension_api_rejects_unrelated_instagram_fallback(monkeypatch):
    monkeypatch.setattr("app.api.extension.validate_public_media_url", lambda url: url)
    response = TestClient(app).post("/api/extension/download", headers={"X-StreamDock-Extension": "1"}, json={
        "stream_url": "https://www.instagram.com/reel/Video_1/",
        "instagram_media_url": "https://cdninstagram.com.evil.test/video.mp4",
    })
    assert response.status_code == 422


def test_instagram_fallback_keeps_account_cookies_away_from_cdn(monkeypatch, tmp_path):
    from app.services.downloader import VideoAnalysisError
    called = []
    def download(url, title, kind, headers, folder, progress, cancel):
        called.append((url, headers))
        if "www.instagram.com" in url:
            raise VideoAnalysisError("Сервер отклонил доступ")
        assert "Cookie" not in headers and "Authorization" not in headers
        path = folder / "Видео.mp4"
        path.write_bytes(b"video-with-audio")
        return path
    monkeypatch.setattr("app.services.instagram_downloader.download_extension_stream", download)
    files = download_instagram_bundle("https://www.instagram.com/reel/ABC/", "Instagram",
        {"Cookie": "sessionid=test", "Authorization": "secret", "User-Agent": "Chrome"},
        tmp_path, lambda *a: None, Event(), media_url="https://scontent.cdninstagram.com/correct.mp4")
    assert len(called) == 2
    assert files[0].is_file()


def test_instagram_transcript_uses_portable_source_link(monkeypatch, tmp_path):
    from app.services.transcriber import transcribe_local_file
    captured = {}
    def transcribe(*args, **options):
        captured.update(options)
        return []
    monkeypatch.setattr("app.services.transcriber._transcribe_source", transcribe)
    audio = tmp_path / "Аудио.m4a"
    audio.write_bytes(b"audio")
    transcribe_local_file(audio, "Ролик Instagram ABC.m4a", tmp_path, lambda *a: None, Event(),
                          source_url="https://www.instagram.com/reel/ABC/")
    assert captured["source_value"] == "https://www.instagram.com/reel/ABC/"
    assert captured["source_label"] == "Ссылка"
    assert captured["source_info"]["title"] == "Ролик Instagram ABC"
    assert captured["source_info"]["recognition_title"] == "Ролик"


def test_instagram_drm_error_does_not_trigger_fallback(monkeypatch, tmp_path):
    from app.services.downloader import VideoAnalysisError
    calls = []
    def blocked(url, *args):
        calls.append(url)
        raise VideoAnalysisError("Поток защищён DRM и не может быть скачан")
    monkeypatch.setattr("app.services.instagram_downloader.download_extension_stream", blocked)
    with pytest.raises(InstagramDownloadError, match="DRM"):
        download_instagram_bundle("https://www.instagram.com/reel/ABC/", "Instagram", {}, tmp_path,
                                  lambda *a: None, Event(), media_url="https://scontent.cdninstagram.com/full.mp4")
    assert len(calls) == 1
    from app.services.instagram_state import load_state
    folders = list(tmp_path.iterdir())
    assert len(folders) == 1
    assert load_state(folders[0]).stages["bundle"] == "failed"
