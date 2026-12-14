import json
import time
from threading import Event

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.download_checkpoint import DownloadCheckpoint
from app.services.downloader import VideoAnalysisError
from app.services.extension_requests import ExtensionReceipts, RequestReceipt
from app.services.task_manager import TaskManager
from scripts import streamdock_cli as cli


HEADERS = {"X-StreamDock-Extension": "1"}
QUEUE = "/api/extension/queue"


@pytest.fixture
def queue_app(monkeypatch, tmp_path):
    manager = TaskManager(tmp_path)
    monkeypatch.setattr("app.api.tasks.task_manager", manager)
    monkeypatch.setattr("app.api.extension.task_manager", manager)
    monkeypatch.setattr("app.api.extension.validate_public_media_url", lambda url: url)
    client = TestClient(app)

    def request(self, path, *, method="GET", payload=None):
        response = client.request(method, path, json=payload, headers=HEADERS)
        if response.is_error:
            raise cli.ApiError(response.status_code)
        return response.json()

    monkeypatch.setattr(cli.StreamDock, "request", request)
    return manager, client


def enqueue_browser(client, task_id, title, *, source_id=None):
    response = client.post("/api/extension/download", headers=HEADERS, json={
        "stream_url": f"https://example.com/{source_id or task_id}.mp4",
        "stream_kind": "video", "title": title, "client_request_id": task_id,
    })
    assert response.status_code == 202
    return response.json()["task_id"]


def wait_until(predicate):
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert predicate()


def test_cli_transcribes_saved_file_while_queue_downloads_next_video(queue_app, monkeypatch, tmp_path, capsys):
    manager, _ = queue_app
    downloads, sources = [], []
    second_started, first_transcribed = Event(), Event()

    def download(url, title, stream_kind, headers, directory, update, cancel_event, **kwargs):
        downloads.append(title)
        if title == "Урок 2":
            second_started.set()
            assert first_transcribed.wait(8)
        path = directory / f"{title}.mp4"
        path.write_bytes(b"video")
        return path

    def transcribe(path, name, directory, update, cancel_event, **options):
        assert path == tmp_path / name and path.read_bytes() == b"video"
        assert second_started.wait(3)
        assert options["language"] == "ru" and options["engine"] == "hybrid"
        assert options["formats"] == ("md", "txt") and options["include_timestamps"]
        sources.append(name)
        outputs = [directory / f"{path.stem}.{suffix}" for suffix in options["formats"]]
        for output in outputs:
            output.write_text("текст", encoding="utf-8")
        first_transcribed.set()
        return outputs

    monkeypatch.setattr("app.services.task_manager.download_extension_stream", download)
    monkeypatch.setattr("app.services.task_manager.transcribe_local_file", transcribe)
    assert cli.main(["download", "https://example.com/1.mp4", "https://example.com/2.mp4",
                     "--prefix", "Урок", "--transcribe", "--timeout", "12"]) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(rows) == 2
    assert all(r["status"] == r["transcription"]["status"] == "completed" for r in rows)
    assert [f["name"] for f in rows[0]["transcription"]["files"]] == ["Урок 1.md", "Урок 1.txt"]
    assert cli.main(["transcribe", rows[0]["task_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["task_id"] == rows[0]["transcription"]["task_id"]
    assert downloads == ["Урок 1", "Урок 2"] and sources == ["Урок 1.mp4", "Урок 2.mp4"]
    assert all((tmp_path / name).read_bytes() == b"video" for name in sources)


def test_transcribe_checks_original_file_after_restart(queue_app, monkeypatch, tmp_path):
    manager, client = queue_app
    task_id = "saved-video-001"
    endpoint = f"/api/extension/download/{task_id}/transcribe"
    assert client.post(endpoint).status_code == 403
    assert client.post(endpoint, headers=HEADERS).status_code == 404
    path = tmp_path / "Видео.mp4"
    path.write_bytes(b"original")
    receipts = ExtensionReceipts(tmp_path)
    receipts.write(task_id, RequestReceipt(state="completed", kind="stream",
                                          files=[receipts.file(path, "video")]))
    assert manager.get(task_id).status == "completed"
    path.rename(tmp_path / "Оригинал.mp4")
    path.write_bytes(b"replacement")
    called = []
    monkeypatch.setattr(manager, "create_file_transcription", lambda *args, **kwargs: called.append(args))
    assert client.post(endpoint, headers=HEADERS).status_code == 409
    assert not called and path.read_bytes() == b"replacement"


def test_cli_and_extension_share_progress_and_download_order(queue_app, monkeypatch, capsys, tmp_path):
    manager, client = queue_app
    first_started, allow_first, second_started, allow_second = (Event() for _ in range(4))

    def download(url, title, stream_kind, headers, directory, update, cancel_event, **kwargs):
        started, allowed = (first_started, allow_first) if title == "Из CLI" else (second_started, allow_second)
        update("downloading", 40, "Скачиваем", {"video_quality": 2160})
        started.set()
        assert allowed.wait(3)
        path = tmp_path / f"{title}.mp4"
        path.write_bytes(b"video")
        return path

    monkeypatch.setattr("app.services.task_manager.download_extension_stream", download)
    try:
        assert cli.main(["download", "https://example.com/cli.mp4", "--title", "Из CLI",
                         "--request-id", "cli-first-01", "--no-wait"]) == 0
        assert first_started.wait(3)
        enqueue_browser(client, "chrome-second-02", "Из Chrome")
        rows = client.get(QUEUE, headers=HEADERS).json()["jobs"]
        assert [(row["job_id"], row["task"]["stage"]) for row in rows] == [
            ("cli-first-01", "downloading"), ("chrome-second-02", "queued"),
        ]
        assert [row["task"]["video_quality"] for row in rows] == [2160, None]
        assert not second_started.is_set()
        capsys.readouterr()
        assert cli.main(["queue"]) == 0
        assert [(row["task_id"], row["stage"]) for row in json.loads(capsys.readouterr().out)["jobs"]] == [
            ("cli-first-01", "downloading"), ("chrome-second-02", "queued"),
        ]
        allow_first.set()
        assert second_started.wait(3)
        assert manager.get("cli-first-01").status == "completed"
    finally:
        allow_first.set()
        allow_second.set()
    wait_until(lambda: not manager.active_tasks())
    restored = TaskManager(tmp_path).download_queue()
    assert [(row.task.status, row.task.video_quality) for row in restored] == [("completed", 2160)] * 2


def test_clear_preserves_active_transfer_and_saved_media(queue_app, monkeypatch, tmp_path, capsys):
    manager, client = queue_app
    active_started, release = Event(), Event()
    calls = []

    def download(url, title, stream_kind, headers, directory, update, cancel_event, *, checkpoint, **kwargs):
        calls.append(title)
        if title == "Прервано":
            (checkpoint.media_directory / "media.mp4.part").write_bytes(b"partial")
            raise VideoAnalysisError("Обрыв связи")
        if title == "Скачивается":
            active_started.set()
            assert release.wait(3)
        target = tmp_path / f"{title}.mp4"
        target.write_bytes(b"finished")
        return target

    monkeypatch.setattr("app.services.task_manager.download_extension_stream", download)
    try:
        enqueue_browser(client, "saved-video-01", "Готово")
        wait_until(lambda: not manager.active_tasks())
        enqueue_browser(client, "failed-video-02", "Прервано")
        wait_until(lambda: not manager.active_tasks())
        checkpoint = manager.get("failed-video-02").download_checkpoint
        assert checkpoint.has_data()
        enqueue_browser(client, "active-video-03", "Скачивается")
        assert active_started.wait(3)
        enqueue_browser(client, "waiting-video-04", "Ожидает", source_id="failed-video-02")
        assert cli.main(["clear", "failed-video-02"]) == 0
        assert json.loads(capsys.readouterr().out)["removed"] == ["failed-video-02"]
        assert checkpoint.has_data()
        result = client.post(f"{QUEUE}/clear", headers=HEADERS).json()
        assert set(result["removed"]) == {"saved-video-01", "waiting-video-04"}
        assert result["kept_active"] == ["active-video-03"]
        assert result["errors"] == {}
        assert not checkpoint.directory.exists()
        assert (tmp_path / "Готово.mp4").read_bytes() == b"finished"
        assert not manager.get("active-video-03").cancel_event.is_set()
        assert [row["job_id"] for row in client.get(QUEUE, headers=HEADERS).json()["jobs"]] == ["active-video-03"]
        assert "Ожидает" not in calls
    finally:
        release.set()
    wait_until(lambda: not manager.active_tasks())


def test_old_queue_can_be_imported_cleared_and_stays_cleared_after_restart(queue_app, tmp_path, monkeypatch):
    _, client = queue_app
    old_id = "legacy-failed-123"
    checkpoint = DownloadCheckpoint(tmp_path, "https://example.com/legacy.m3u8")
    with checkpoint.acquire():
        checkpoint.set_owner(old_id)
        (checkpoint.media_directory / "media.mp4.part").write_bytes(b"partial")
    ExtensionReceipts(tmp_path).write(old_id, RequestReceipt(state="failed", kind="stream", fingerprint=checkpoint.key))
    observed = [{"job_id": old_id, "title": "Старый эфир", "source_host": "example.com",
                 "queued_at": 1, "finished": "failed"}]
    assert client.get(QUEUE).status_code == 403
    assert client.post(f"{QUEUE}/clear").status_code == 403
    synced = client.post(f"{QUEUE}/sync", headers=HEADERS, json=observed).json()
    assert synced["jobs"][0]["job_id"] == old_id
    assert synced["jobs"][0]["task"]["status"] == "failed"
    assert client.post(f"{QUEUE}/clear", headers=HEADERS).json()["removed"] == [old_id]
    assert not checkpoint.directory.exists()
    monkeypatch.setattr("app.api.extension.task_manager", TaskManager(tmp_path))
    assert client.post(f"{QUEUE}/sync", headers=HEADERS, json=observed).json() == {
        "jobs": [], "removed": [old_id],
    }


def test_telegram_waits_for_its_slot_before_receiving_bytes(queue_app, monkeypatch, tmp_path):
    manager, client = queue_app
    first_started, release = Event(), Event()

    def download(*args, **kwargs):
        first_started.set()
        assert release.wait(3)
        path = tmp_path / "first.mp4"
        path.write_bytes(b"video")
        return path

    monkeypatch.setattr("app.services.task_manager.download_extension_stream", download)
    monkeypatch.setattr("app.services.browser_download.probe_media_tracks", lambda path: (True, True, None))
    try:
        enqueue_browser(client, "first-video-01", "Первая загрузка")
        assert first_started.wait(3)
        receiver_path = "/api/extension/browser-download"
        task_id = "telegram-video-02"
        assert client.post(receiver_path, headers=HEADERS, json={
            "filename": "Telegram.mp4", "total_bytes": 5, "client_request_id": task_id,
        }).status_code == 202
        path = f"{receiver_path}/{task_id}?offset=0"
        assert client.put(path, headers=HEADERS, content=b"video").status_code == 404
        assert manager.get(task_id).stage == "queued"
        manager._browser_downloads[task_id]._last_activity = time.monotonic() - 121
        release.set()
        wait_until(lambda: manager.browser_download(task_id) is not None)
        assert client.put(path, headers=HEADERS, content=b"video").json() == {"offset": 5}
        wait_until(lambda: manager.get(task_id).status == "completed")
        assert (tmp_path / "Telegram.mp4").read_bytes() == b"video"
    finally:
        release.set()
