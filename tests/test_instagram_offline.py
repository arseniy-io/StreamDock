import os
from pathlib import Path
from threading import Event
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.instagram_downloader import download_instagram_bundle, transcribe_saved_instagram_bundle
from app.services.instagram_state import load_state
from app.services.task_manager import TaskManager
from app.services.transcriber import TranscriptionError


URL = "https://www.instagram.com/reel/Offline_1/"


def wait(manager, task_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        task = manager.get(task_id)
        if task.status in {"completed", "failed", "cancelled"}:
            return task
        time.sleep(.01)
    raise AssertionError("Задача не завершилась")


@pytest.fixture
def offline_chain(monkeypatch):
    calls = {"network": [], "text": [], "offline": False}

    def download(url, title, kind, headers, folder, progress, cancel, **options):
        assert not calls["offline"], "После сохранения медиа не должно быть запросов к Instagram"
        calls["network"].append((url, title, kind, dict(headers), set(options)))
        path = folder / "Видео.mp4"
        path.write_bytes(url.encode())
        return path

    def audio(video, destination, cancel):
        destination.write_bytes(video.read_bytes() + b"-audio")
        return destination

    def speech(source, name, folder, progress, cancel, **options):
        assert source.is_file()
        calls["text"].append({"source": source, "folder": folder, "options": options})
        paths = []
        for extension in options["formats"]:
            path = folder / f"Ролик - транскрибация.{extension}"
            path.write_text("Распознанный текст", encoding="utf-8")
            paths.append(path)
        return paths

    monkeypatch.setattr("app.services.instagram_downloader.download_extension_stream", download)
    monkeypatch.setattr("app.services.instagram_downloader.extract_instagram_audio", audio)
    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", speech)
    monkeypatch.setattr("app.services.instagram_downloader.probe_saved_media", lambda *args: {"duration_seconds": 10, "has_audio": True, "has_video": True})
    monkeypatch.setattr("app.services.instagram_downloader.detect_instagram_language", lambda *args: {"language": "ru", "confirmed": True})
    return calls, speech


def test_both_choices_use_identical_download_before_local_text(offline_chain, tmp_path):
    calls, _ = offline_chain
    download_instagram_bundle(URL, "Ролик", {"Cookie": "session"}, tmp_path, lambda *args: None, Event())
    assert not calls["text"]

    def progress(stage, *args):
        if stage == "media_ready":
            calls["offline"] = True

    files = download_instagram_bundle(URL, "Ролик", {"Cookie": "session"}, tmp_path, progress, Event(), include_transcription=True)
    assert calls["network"][0] == calls["network"][1]
    assert len(calls["network"]) == 2
    assert len(calls["text"]) == 1
    assert calls["text"][0]["source"].parent == files[0].parent
    assert any(item.role == "transcript" for item in load_state(files[0].parent).files)


def test_finished_video_is_exposed_while_local_model_is_busy(offline_chain, monkeypatch, tmp_path):
    calls, speech = offline_chain
    entered, release = Event(), Event()

    def blocked(*args, **kwargs):
        calls["offline"] = True
        entered.set()
        assert release.wait(4)
        return speech(*args, **kwargs)

    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", blocked)
    manager = TaskManager(tmp_path)
    task = manager.create_extension_download(URL, title="Ролик", stream_kind="video", request_headers={}, include_transcription=True)
    try:
        assert entered.wait(3)
        running = manager.get(task.task_id)
        assert running.status == "running"
        assert running.media_ready
        assert any(running.file_roles.get(path.resolve()) == "video" and path.is_file() for path in running.files)
        assert len(calls["network"]) == 1
    finally:
        release.set()
    assert wait(manager, task.task_id).status == "completed"


def test_saved_bundle_can_be_transcribed_with_instagram_completely_unavailable(offline_chain, tmp_path):
    calls, _ = offline_chain
    saved = download_instagram_bundle(URL, "Ролик", {}, tmp_path, lambda *args: None, Event())
    folder = saved[0].parent
    original = saved[0].read_bytes()
    calls["offline"] = True
    files = transcribe_saved_instagram_bundle(tmp_path, load_state(folder).bundle_id, lambda *args: None, Event(),
                                             transcription_options={"engine": "whisper", "language": "ru", "formats": ("md", "srt")},
                                             reuse_existing=False)
    assert len(calls["network"]) == 1
    assert {path.parent for path in files} == {folder}
    assert {".md", ".srt"} <= {path.suffix for path in files}
    assert saved[0].read_bytes() == original


@pytest.fixture
def local_api(offline_chain, monkeypatch, tmp_path):
    manager = TaskManager(tmp_path)
    monkeypatch.setattr("app.api.tasks.task_manager", manager)
    monkeypatch.setattr("app.api.tasks.DOWNLOADS_DIR", tmp_path)
    return TestClient(app), manager, tmp_path


def plain_video(root):
    files = download_instagram_bundle(URL, "Ролик", {}, root, lambda *args: None, Event())
    return files[0], load_state(files[0].parent).bundle_id


def test_separate_upload_saves_text_with_original_media_and_keeps_older_text(local_api):
    client, manager, root = local_api
    video, bundle_id = plain_video(root)
    original_files = {path: path.read_bytes() for path in video.parent.iterdir() if path.is_file()}
    for _ in range(2):
        response = client.post("/api/tasks/transcription/file", params={"filename": video.name, "language": "ru", "formats": "md,srt"},
                               content=video.read_bytes())
        assert response.status_code == 202, response.text
        assert response.json()["bundle_id"] == bundle_id
        completed = wait(manager, response.json()["task_id"])
        assert completed.status == "completed"
        assert completed.output_folder == video.parent
        assert completed.transcript_path.parent == video.parent
        assert client.get(f"/api/tasks/{completed.task_id}/transcript").status_code == 200
    assert len(list(video.parent.glob("*транскрибация*.md"))) == 2
    for path, value in original_files.items():
        if path.name != "Состояние.md":
            assert path.read_bytes() == value
    assert len(list(root.iterdir())) == 1


def test_duplicate_content_uses_file_time_to_find_the_selected_folder(local_api):
    client, manager, root = local_api
    first, _ = plain_video(root)
    second, second_id = plain_video(root)
    os.utime(first, (1_700_000_000, 1_700_000_000))
    os.utime(second, (1_700_000_010, 1_700_000_010))
    response = client.post("/api/tasks/transcription/file", params={"filename": second.name, "language": "ru",
        "last_modified_ms": second.stat().st_mtime_ns // 1_000_000}, content=second.read_bytes())
    assert response.status_code == 202, response.text
    assert response.json()["bundle_id"] == second_id
    assert wait(manager, response.json()["task_id"]).status == "completed"
    assert not list(first.parent.glob("*транскрибация*"))
    assert list(second.parent.glob("*транскрибация.md"))


def test_ambiguous_duplicates_require_folder_choice_then_use_that_folder(local_api):
    client, manager, root = local_api
    first, first_id = plain_video(root)
    second, second_id = plain_video(root)
    response = client.post("/api/tasks/transcription/file", params={"filename": first.name}, content=first.read_bytes())
    assert response.status_code == 409
    assert {item["bundle_id"] for item in response.json()["detail"]["bundles"]} == {first_id, second_id}
    assert not list(root.rglob("*транскрибация*"))
    response = client.post("/api/tasks/transcription/file", params={"filename": first.name, "source_bundle_id": first_id, "language": "ru"},
                           content=first.read_bytes())
    assert response.status_code == 202, response.text
    assert wait(manager, response.json()["task_id"]).output_folder == first.parent
    assert not list(second.parent.glob("*транскрибация*"))


def test_explicit_folder_cannot_be_used_for_an_unrelated_file(local_api):
    client, manager, root = local_api
    video, bundle_id = plain_video(root)
    response = client.post("/api/tasks/transcription/file", params={"filename": video.name, "source_bundle_id": bundle_id},
                           content=b"unrelated media")
    assert response.status_code == 409
    assert manager.active_tasks() == []
    assert video.is_file()


def test_failed_local_transcription_preserves_source_folder(local_api, monkeypatch):
    client, manager, root = local_api
    video, _ = plain_video(root)
    original = video.read_bytes()

    def failed(*args, **kwargs):
        raise TranscriptionError("Нет распознаваемой речи")

    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", failed)
    response = client.post("/api/tasks/transcription/file", params={"filename": video.name, "language": "ru"}, content=original)
    assert response.status_code == 202
    failed_task = wait(manager, response.json()["task_id"])
    assert failed_task.status == "failed"
    assert failed_task.output_folder == video.parent
    assert video.read_bytes() == original
    assert (video.parent / "Источник.md").is_file()


def test_manual_text_keeps_original_download_idempotent(local_api):
    client, manager, root = local_api
    first = manager.create_extension_download(URL, title="Ролик", stream_kind="video", request_headers={},
                                              client_request_id="original-download")
    assert wait(manager, first.task_id).status == "completed"
    video = first.files[0]
    response = client.post("/api/tasks/transcription/file", params={"filename": video.name, "language": "ru"}, content=video.read_bytes())
    assert response.status_code == 202
    assert wait(manager, response.json()["task_id"]).status == "completed"
    repeated = manager.create_extension_download(URL, title="Ролик", stream_kind="video", request_headers={},
                                                 client_request_id="original-download")
    assert repeated.task_id == first.task_id
    assert not load_state(video.parent).parameters.include_transcription


def test_resume_failed_manual_text_does_not_contact_instagram(local_api, offline_chain, monkeypatch):
    client, manager, root = local_api
    calls, speech = offline_chain
    video, bundle_id = plain_video(root)

    def failed(*args, **kwargs):
        raise TranscriptionError("Временная ошибка модели")

    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", failed)
    response = client.post("/api/tasks/transcription/file", params={"filename": video.name, "language": "ru"}, content=video.read_bytes())
    assert wait(manager, response.json()["task_id"]).status == "failed"
    calls["offline"] = True
    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", speech)
    resumed = manager.resume_instagram_bundle(bundle_id)
    assert wait(manager, resumed.task_id).status == "completed"
    assert len(calls["network"]) == 1
    assert video.is_file()
