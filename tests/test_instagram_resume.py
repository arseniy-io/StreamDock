import time
from threading import Event

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.instagram_details import InstagramParameters
from app.services.instagram_details import normalize_ytdlp, sha256
from app.services.instagram_downloader import InstagramDownloadError, download_instagram_bundle
from app.services.instagram_state import load_state, reserve_bundle, verify_resume
from app.services.task_manager import TaskManager, TaskRecord
from app.services.transcriber import TranscriptionError

URL = "https://www.instagram.com/reel/Resume_1/"


@pytest.fixture
def chain(monkeypatch):
    calls = {"download": 0, "audio": 0, "text": 0}
    def download(url, title, kind, headers, folder, progress, cancel, **options):
        calls["download"] += 1
        assert load_state(folder).bundle_id
        if options.get("metadata_callback"):
            info = {"extractor_key": "Instagram", "webpage_url": url, "id": "Resume_1",
                    "like_count": 0, "comment_count": 2, "description": "Полное описание"}
            options["metadata_callback"](normalize_ytdlp(info, url, "2026-10-14T09:00:00+00:00").model_dump(mode="json"))
        path = folder / "Видео.mp4"
        path.write_bytes(b"fake-media")
        return path.resolve()
    def audio(video, path, cancel):
        calls["audio"] += 1
        path.write_bytes(b"fake-audio")
        return path.resolve()
    def text(audio, name, folder, progress, cancel, **options):
        calls["text"] += 1
        paths = []
        for ext in options["formats"]:
            path = folder / f"Ролик - транскрибация.{ext}"
            path.write_text("# Речь\n\n[00:00] Текст распознанной речи.", encoding="utf-8")
            paths.append(path)
        return paths
    monkeypatch.setattr("app.services.instagram_downloader.download_extension_stream", download)
    monkeypatch.setattr("app.services.instagram_downloader.extract_instagram_audio", audio)
    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", text)
    monkeypatch.setattr("app.services.instagram_downloader.probe_saved_media", lambda *a: {"duration_seconds": 20, "has_audio": True, "has_video": True})
    monkeypatch.setattr("app.services.instagram_downloader.detect_instagram_language", lambda *a: {"language": "ru", "confirmed": True})
    return calls, text


def wait(task):
    deadline = time.monotonic() + 3
    while task.status in {"pending", "running"} and time.monotonic() < deadline:
        time.sleep(0.01)
    assert task.status not in {"pending", "running"}


def test_details_require_md_but_keep_other_selected_formats(chain, tmp_path):
    files = download_instagram_bundle(URL, "Ролик", {}, tmp_path, lambda *a: None, Event(),
        include_details=True, include_transcription=True, transcription_options={"formats": ("srt",)})
    names = {path.name for path in files}
    assert {"Источник.md", "Ролик.md", "Состояние.md", "Аудио.m4a", "Видео.mp4"} <= names
    assert any(path.suffix == ".srt" for path in files)
    state = load_state(files[0].parent)
    assert any(item.role == "transcript" and item.name.endswith(".md") for item in state.files)
    assert state.details.fields["like_count"].value == 0
    assert not any(item.name == "Состояние.md" for item in state.files)
    assert state.details.fields["like_count"].observed_at == "2026-10-14T09:00:00+00:00"


def test_resume_after_text_failure_reuses_media_and_retains_card(chain, monkeypatch, tmp_path):
    calls, good_text = chain
    def fail(*args, **kwargs):
        raise TranscriptionError("Не удалось распознать речь")
    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", fail)
    manager = TaskManager(tmp_path)
    first = manager.create_extension_download(URL, title="Ролик", stream_kind="video", request_headers={},
                                              include_details=True, include_transcription=True)
    assert first.bundle_id and first.output_folder
    wait(first)
    assert first.status == "failed"
    assert (first.output_folder / "Ролик.md").is_file()
    media_hash = sha256(first.files[0])
    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", good_text)
    second = manager.resume_instagram_bundle(first.bundle_id)
    wait(second)
    assert second.status == "completed"
    assert second.output_folder == first.output_folder
    assert calls["download"] == 1 and calls["audio"] == 1
    assert sha256(first.files[0]) == media_hash
    assert second.transcript_path is not None
    assert second.details_status == "limited"
    assert "Часть данных" in second.message


def test_completed_resume_and_cancel_preserve_previous_files(chain, tmp_path):
    manager = TaskManager(tmp_path)
    first = manager.create_extension_download(URL, title="Ролик", stream_kind="video", request_headers={}, include_transcription=True)
    wait(first)
    original = {path: sha256(path) for path in first.files}
    second = manager.resume_instagram_bundle(first.bundle_id)
    wait(second)
    manager.cancel(second.task_id)
    assert second.cleanup_complete.wait(2)
    assert second.status == "cancelled"
    # Состояние обновляется, но прежние пользовательские медиа и текст не удаляются.
    for path, digest in original.items():
        assert path.is_file()
        if path.name != "Состояние.md":
            assert sha256(path) == digest


def test_resume_preserves_user_edits_and_does_not_rerun_text(chain, tmp_path):
    calls, _ = chain
    files = download_instagram_bundle(URL, "Ролик", {}, tmp_path, lambda *a: None, Event(), include_transcription=True)
    folder = files[0].parent
    state = load_state(folder)
    transcript = next(path for path in files if "транскрибация" in path.name)
    transcript.write_text("Мой исправленный текст", encoding="utf-8")
    download_instagram_bundle(URL, "Ролик", {}, tmp_path, lambda *a: None, Event(), include_transcription=True, bundle_id=state.bundle_id)
    assert transcript.read_text(encoding="utf-8") == "Мой исправленный текст"
    assert calls["text"] == 1
    loaded = load_state(folder)
    assert loaded.perceptual_review.startswith("Устарела")
    assert next(item for item in loaded.files if item.role == "transcript").user_edited


def test_resume_rejects_modified_media_and_active_bundle(chain, monkeypatch, tmp_path):
    files = download_instagram_bundle(URL, "Ролик", {}, tmp_path, lambda *a: None, Event())
    state = load_state(files[0].parent)
    files[0].write_bytes(b"modified")
    with pytest.raises(ValueError, match="изменён"):
        verify_resume(files[0].parent, state)
    manager = TaskManager(tmp_path)
    manager._tasks["active"] = TaskRecord(task_id="active", status="running", bundle_id=state.bundle_id)
    with pytest.raises(ValueError, match="уже"):
        manager.resume_instagram_bundle(state.bundle_id)


@pytest.mark.parametrize("names", [["Источник.md"], ["Ролик.md", "Источник.md", "Состояние.md"], ["Речь.txt", "Речь.srt"]])
def test_metadata_and_non_md_text_never_open_in_transcript_editor(monkeypatch, tmp_path, names):
    files = []
    for name in names:
        path = tmp_path / name
        path.write_text("Содержимое", encoding="utf-8")
        files.append(path)
    task = TaskRecord(task_id="no-transcript", status="completed", files=files,
                      file_roles={path: "metadata" for path in files})
    monkeypatch.setattr("app.api.tasks.DOWNLOADS_DIR", tmp_path)
    monkeypatch.setattr("app.api.tasks.task_manager.get", lambda _: task)
    client = TestClient(app)
    assert client.get("/api/tasks/no-transcript/transcript").status_code == 404
    assert client.patch("/api/tasks/no-transcript/transcript", json={"content": "overwrite"}).status_code == 404
    assert client.get("/api/tasks/no-transcript").json()["has_editable_transcript"] is False
    assert all(path.read_text(encoding="utf-8") == "Содержимое" for path in files)


def test_patch_updates_transcript_hash_and_invalidates_review(chain, monkeypatch, tmp_path):
    manager = TaskManager(tmp_path)
    task = manager.create_extension_download(URL, title="Ролик", stream_kind="video", request_headers={}, include_details=True, include_transcription=True)
    wait(task)
    monkeypatch.setattr("app.api.tasks.task_manager.get", manager.get)
    monkeypatch.setattr("app.api.tasks.DOWNLOADS_DIR", tmp_path)
    response = TestClient(app).patch(f"/api/tasks/{task.task_id}/transcript", json={"content": "# Исправленная речь"})
    assert response.status_code == 200
    state = load_state(task.output_folder)
    item = next(item for item in state.files if item.name == task.transcript_path.name)
    assert item.sha256 == sha256(task.transcript_path)
    assert item.user_edited and state.perceptual_review.startswith("Устарела")


def test_repeated_creation_after_server_restart_recovers_existing_bundle(chain, tmp_path):
    first_manager = TaskManager(tmp_path)
    options = dict(title="Ролик", stream_kind="video", request_headers={}, include_details=True,
                   include_transcription=True, client_request_id="persistent-request-123")
    first = first_manager.create_extension_download(URL, **options)
    wait(first)
    # Только unit test с заглушками моделей: новый manager имитирует потерю памяти сервера.
    restarted_manager = TaskManager(tmp_path)
    recovered = restarted_manager.create_extension_download(URL, **options)
    wait(recovered)
    assert recovered.bundle_id == first.bundle_id
    assert recovered.output_folder == first.output_folder
    assert list(tmp_path.glob("Ролик Instagram *")) == [first.output_folder]
    assert recovered.task_id == first.task_id
    assert chain[0]["download"] == 1 and chain[0]["text"] == 1
