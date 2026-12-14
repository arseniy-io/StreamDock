import shutil
import subprocess
import time
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import browser_download
from app.services.browser_download import MAX_BROWSER_CHUNK
from app.services.downloader import DownloadCancelled, validate_video_url
from app.services.task_manager import TaskManager


HEADERS = {"X-StreamDock-Extension": "1"}


def wait_terminal(task):
    deadline = time.monotonic() + 5
    while task.status not in {"completed", "failed", "cancelled"} and time.monotonic() < deadline:
        time.sleep(0.01)
    assert task.status in {"completed", "failed", "cancelled"}


@pytest.fixture
def transfer(tmp_path, monkeypatch):
    manager = TaskManager(tmp_path)
    monkeypatch.setattr("app.api.extension.task_manager", manager)
    monkeypatch.setattr(browser_download, "probe_media_tracks", lambda path: (True, True, None))
    yield TestClient(app), manager
    manager.cancel_all()
    for task in list(manager._tasks.values()):
        wait_terminal(task)


def create(client, size=6, request_id="telegram-test", filename="sample.mp4"):
    response = client.post("/api/extension/browser-download", headers=HEADERS, json={
        "filename": filename, "total_bytes": size, "mime_type": "video/mp4",
        "client_request_id": request_id,
    })
    assert response.status_code == 202, response.text
    return response.json()["task_id"]


def test_parts_are_ordered_idempotent_and_video_with_audio_is_supported(transfer):
    client, manager = transfer
    task_id = create(client)
    assert create(client) == task_id
    target = f"/api/extension/browser-download/{task_id}"
    receiver = manager.browser_download(task_id)
    temporary = receiver.path
    assert client.put(target + "?offset=2", headers=HEADERS, content=b"abc").status_code == 409
    for _ in range(2):
        assert client.put(target + "?offset=0", headers=HEADERS, content=b"abc").json() == {"offset": 3}
    assert client.put(target + "?offset=0", headers=HEADERS, content=b"bad").status_code == 409
    assert client.get(target, headers=HEADERS).json()["offset"] == 3
    assert client.put(target + "?offset=3", headers=HEADERS, content=b"def").json() == {"offset": 6}
    task = manager.get(task_id)
    wait_terminal(task)
    assert task.status == "completed"
    assert task.progress == 100
    assert task.files[0].read_bytes() == b"abcdef"
    assert not temporary.exists()


def test_cancellation_removes_partial_file_and_rejects_late_chunks(transfer):
    client, manager = transfer
    task_id = create(client)
    target = f"/api/extension/browser-download/{task_id}"
    temporary = manager.browser_download(task_id).path
    client.put(target + "?offset=0", headers=HEADERS, content=b"abc")
    cancellation = f"/api/extension/requests/{task_id}/cancel"
    assert client.post(cancellation, headers=HEADERS).json()["state"] == "cancelling"
    task = manager.get(task_id)
    wait_terminal(task)
    assert task.status == "cancelled"
    assert not temporary.exists()
    assert not list(manager.output_directory.glob("*.mp4"))
    assert client.put(target + "?offset=3", headers=HEADERS, content=b"def").status_code == 404
    assert manager.remove_terminal(task_id)


def test_telegram_video_without_audio_is_not_saved(transfer, monkeypatch):
    client, manager = transfer
    monkeypatch.setattr(browser_download, "probe_media_tracks", lambda path: (True, False, None))
    task_id = create(client, size=3)
    temporary = manager.browser_download(task_id).path
    assert client.put(f"/api/extension/browser-download/{task_id}?offset=0", headers=HEADERS,
                      content=b"abc").status_code == 200
    task = manager.get(task_id)
    wait_terminal(task)
    assert task.status == "failed"
    assert "звуковой дорожки" in task.error
    assert not temporary.exists()
    assert not list(manager.output_directory.glob("*.mp4"))


def test_closed_tab_and_idle_timeout_clean_up(transfer, monkeypatch):
    client, manager = transfer
    first = create(client)
    temporary = manager.browser_download(first).path
    client.post(f"/api/extension/browser-download/{first}/fail", headers=HEADERS)
    wait_terminal(manager.get(first))
    assert manager.get(first).status == "failed"
    assert "Telegram" in manager.get(first).error
    assert not temporary.exists()
    monkeypatch.setattr(browser_download, "BROWSER_IDLE_TIMEOUT", 0.02)
    second = create(client, request_id="telegram-timeout")
    wait_terminal(manager.get(second))
    assert manager.get(second).status == "failed"
    assert not list(manager.output_directory.glob("*.mp4"))


def test_rejects_missing_marker_oversized_parts_and_invalid_payloads(transfer):
    client, manager = transfer
    assert client.post("/api/extension/browser-download", json={
        "filename": "x.mp4", "total_bytes": 1, "client_request_id": "some-test"
    }).status_code == 403
    for size in (0, -1, 20 * 1024**3 + 1):
        assert client.post("/api/extension/browser-download", headers=HEADERS, json={
            "filename": "x.mp4", "total_bytes": size, "client_request_id": "some-test"
        }).status_code == 422
    task_id = create(client, size=MAX_BROWSER_CHUNK * 2)
    target = f"/api/extension/browser-download/{task_id}"
    assert client.get(target).status_code == 403
    assert client.put(target + "?offset=0", content=b"x").status_code == 403
    assert client.post(target + "/fail").status_code == 403
    assert client.put(target + "?offset=0", headers=HEADERS, content=b"x" * (MAX_BROWSER_CHUNK + 1)).status_code == 413
    assert client.put(target + "?offset=0", headers=HEADERS, content=b"").status_code == 409
    assert manager.browser_download(task_id).offset == 0


def test_preserves_existing_files_and_checks_real_video(transfer, monkeypatch):
    client, manager = transfer
    existing = manager.output_directory / "sample.mp4"
    existing.write_bytes(b"user-file")
    task_id = create(client, size=3)
    client.put(f"/api/extension/browser-download/{task_id}?offset=0", headers=HEADERS, content=b"abc")
    wait_terminal(manager.get(task_id))
    assert existing.read_bytes() == b"user-file"
    assert manager.get(task_id).files[0].name == "sample (2).mp4"
    monkeypatch.setattr(browser_download, "probe_media_tracks", lambda path: (False, True, None))
    invalid = create(client, size=3, request_id="telegram-invalid")
    client.put(f"/api/extension/browser-download/{invalid}?offset=0", headers=HEADERS, content=b"abc")
    wait_terminal(manager.get(invalid))
    assert manager.get(invalid).status == "failed"
    assert manager.get(invalid).files == []


def test_browser_stops_on_local_write_failure_instead_of_waiting_for_more_chunks(transfer):
    client, manager = transfer
    task_id = create(client)
    target = f"/api/extension/browser-download/{task_id}"
    assert client.put(target + "?offset=0", headers=HEADERS, content=b"abc").status_code == 200
    receiver = manager.browser_download(task_id)
    receiver.path.write_bytes(b"short")
    response = client.put(target + "?offset=3", headers=HEADERS, content=b"def")
    assert response.status_code == 507
    task = manager.get(task_id)
    wait_terminal(task)
    assert task.status == "failed" and "место" in task.error
    assert not task.files and not receiver.path.exists()


def test_browser_publishes_all_bytes_together_and_keeps_replacement_on_cancel(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_download, "probe_media_tracks", lambda path: (True, True, 1080))
    cancel = Event()
    receiver = browser_download.BrowserDownload("Урок.mp4", 6, "video/mp4")
    receiver.append(0, b"abcdef", cancel)

    def replace_before_acknowledgement(path):
        assert path.read_bytes() == b"abcdef"
        replacement = tmp_path / "replacement.mp4"
        replacement.write_bytes(b"keep")
        replacement.replace(path)
        cancel.set()

    with pytest.raises(DownloadCancelled):
        receiver.receive(tmp_path, lambda *args: None, cancel, file_callback=replace_before_acknowledgement)
    assert (tmp_path / "Урок.mp4").read_bytes() == b"keep"
    assert not receiver.path.exists()


def test_telegram_links_explain_browser_requirement(transfer):
    client, _ = transfer
    with pytest.raises(ValueError, match="Telegram Web"):
        validate_video_url("https://web.telegram.org/k/#-123")
    response = client.post("/api/extension/download", headers=HEADERS, json={
        "stream_url": "https://web.telegram.org/k/stream/test", "title": "Telegram"
    })
    assert response.status_code == 422
    assert "вкладку" in response.json()["detail"]


def test_generated_mp4_survives_real_transfer_and_probe(tmp_path, monkeypatch):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg is needed for the real media integration test")
    source = tmp_path / "source.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=5",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "0.6",
                    "-c:v", "mpeg4", "-c:a", "aac", str(source)], check=True, timeout=20)
    manager = TaskManager(tmp_path / "output")
    monkeypatch.setattr("app.api.extension.task_manager", manager)
    client = TestClient(app)
    data = source.read_bytes()
    task_id = create(client, size=len(data))
    try:
        for offset in range(0, len(data), 2048):
            assert client.put(f"/api/extension/browser-download/{task_id}?offset={offset}",
                              headers=HEADERS, content=data[offset:offset + 2048]).status_code == 200
        task = manager.get(task_id)
        wait_terminal(task)
        assert task.status == "completed", task.error
        assert task.files[0].read_bytes() == data
        assert browser_download.probe_media_tracks(task.files[0]) == (True, True, 64)
    finally:
        manager.cancel_all()
