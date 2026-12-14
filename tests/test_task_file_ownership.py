import time

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.extension_downloader import MediaDnsError
from app.services.task_manager import TaskManager


OPTIONS = {
    "model_name": "large-v3", "language": "ru", "formats": ("md",),
    "include_timestamps": True, "paragraphize": True, "remove_short_fragments": False,
}


def wait_done(task):
    deadline = time.monotonic() + 4
    while task.status in {"pending", "running"} and time.monotonic() < deadline:
        time.sleep(0.01)
    assert task.status not in {"pending", "running"}


def replace_file(path):
    # Старый и новый файлы существуют одновременно, исключаем повторное использование номера.
    replacement = path.with_name("replacement" + path.suffix)
    replacement.write_bytes(b"other file")
    replacement.replace(path)


@pytest.fixture
def local(monkeypatch, tmp_path):
    manager = TaskManager(tmp_path)
    monkeypatch.setattr("app.api.tasks.DOWNLOADS_DIR", tmp_path)
    monkeypatch.setattr("app.api.tasks.task_manager", manager)
    monkeypatch.setattr("app.api.extension.task_manager", manager)

    def video(*args, **kwargs):
        destination = tmp_path / "lesson.mp4"
        destination.write_bytes(b"video")
        return destination

    monkeypatch.setattr("app.services.task_manager.download_video", video)
    monkeypatch.setattr("app.services.task_manager.download_extension_stream", video)
    return manager, TestClient(app)


@pytest.mark.parametrize("extension", [True, False])
@pytest.mark.parametrize("action", ["cancel", "delete"])
def test_replaced_result_is_not_served_or_removed(local, extension, action):
    manager, client = local
    if extension:
        task = manager.create_extension_download(
            "https://media.example/lesson.mp4", title="Урок", stream_kind="video",
            request_headers={}, client_request_id="video-ownership",
        )
    else:
        task = manager.create_video_download("https://media.example/lesson.mp4", 720)
    wait_done(task)
    assert task.status == "completed"
    url = f"/api/tasks/{task.task_id}"
    assert client.get(url + "/files/0").content == b"video"
    path = task.files[0]
    replace_file(path)
    status = client.get(url).json()
    assert status["files"] == []
    assert status["status"] == "failed" and status["stage"] == "error"
    assert not status["media_ready"] and "перемещён" in status["error"]
    if extension:
        assert manager.extension_request_state(task.task_id)["state"] == "failed"
    assert client.get(url + "/files/0").status_code == 404
    assert client.post(url + "/open-folder").status_code == 404
    if action == "cancel":
        assert client.post(url + "/cancel").status_code == 200
        wait_done(task)
        assert task.status == "cancelled"
    else:
        assert client.delete(url).status_code == 204
    assert path.read_bytes() == b"other file"


def test_queue_cancellation_preserves_a_replaced_earlier_result(monkeypatch, tmp_path):
    manager = TaskManager(tmp_path)
    first = tmp_path / "first.mp4"
    second = tmp_path / "second.mp4"

    def download(url, height, directory, report, cancel):
        if url.endswith("/1"):
            first.write_bytes(b"first")
            return first
        replace_file(first)
        second.write_bytes(b"second")
        cancel.set()
        return second

    monkeypatch.setattr("app.services.task_manager.download_video", download)
    task = manager.create_queue_task(
        ({"url": "https://media.example/1"}, {"url": "https://media.example/2"}),
        action="video", height=720, output_format="mp3", bitrate_kbps=192,
        engine="hybrid", text_source="auto", custom_terms=(), **OPTIONS,
    )
    wait_done(task)
    assert task.status == "cancelled"
    assert first.read_bytes() == b"other file" and not second.exists()


@pytest.mark.parametrize("is_upload", [False, True])
def test_late_transcription_cancel_only_removes_owned_outputs(monkeypatch, tmp_path, is_upload):
    manager = TaskManager(tmp_path / "results")
    folder = tmp_path / "input"
    folder.mkdir()
    source = folder / "source.mp4"
    source.write_bytes(b"media")
    other = folder / "keep.txt"
    other.write_bytes(b"keep")

    def transcribe(path, name, directory, report, cancel, **kwargs):
        directory.mkdir()
        output = directory / "transcript.md"
        output.write_bytes(b"late")
        cancel.set()
        return [output]

    monkeypatch.setattr("app.services.task_manager.transcribe_local_file", transcribe)
    task = manager.create_file_transcription(source, "lesson.mp4", temporary_upload=is_upload, **OPTIONS)
    wait_done(task)
    assert task.status == "cancelled" and not task.files
    assert not list(manager.output_directory.iterdir())
    assert source.exists() == (not is_upload)
    assert other.read_bytes() == b"keep"


def test_editor_retains_ownership_after_save_and_rejects_replaced_text(local, monkeypatch, tmp_path):
    manager, client = local
    path = tmp_path / "text.md"

    def transcribe(*args, **kwargs):
        path.write_text("original", encoding="utf-8")
        return [path]

    monkeypatch.setattr("app.services.task_manager.transcribe_local_file", transcribe)
    task = manager.create_file_transcription(tmp_path / "lesson.mp4", "lesson.mp4", **OPTIONS)
    wait_done(task)
    url = f"/api/tasks/{task.task_id}/transcript"
    for text in ("edit 1", "edit 2"):
        assert client.patch(url, json={"content": text}).status_code == 200
        assert client.get(url).json()["content"] == text
    replace_file(path)
    assert client.patch(url, json={"content": "edit 3"}).status_code == 404
    assert client.get(url).status_code == 404
    assert manager.remove_terminal(task.task_id)
    assert path.read_bytes() == b"other file"


def test_dns_failure_can_recover_only_the_matching_request(monkeypatch, local):
    manager, client = local
    url = "https://media.example/lesson.mp4"
    task = manager.create_extension_download(
        url, title="Урок", stream_kind="video", request_headers={}, client_request_id="request-dns-01",
    )
    wait_done(task)

    def offline(value):
        raise MediaDnsError("media.example")

    monkeypatch.setattr("app.api.extension.validate_public_media_url", offline)
    for source, status in ((url, 202), ("https://media.example/other.mp4", 409)):
        response = client.post("/api/extension/download", headers={"X-StreamDock-Extension": "1"},
                               json={"stream_url": source, "client_request_id": task.task_id})
        assert response.status_code == status
