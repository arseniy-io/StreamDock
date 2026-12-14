import time
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.schemas import QueueEntry
from app.services.downloader import DownloadCancelled, VideoAnalysisError
from app.services.extension_requests import ExtensionReceipts, RequestReceipt, RequestRejected
from app.services.task_manager import TaskManager


URL = "https://media.example/master.m3u8?token=temporary"
HEADERS = {"X-StreamDock-Extension": "1"}


def submit(manager, request_id):
    return manager.create_extension_download(URL, title="Ролик", stream_kind="hls",
                                             request_headers={"Cookie": "temporary-cookie"},
                                             client_request_id=request_id)


def until(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.01)
    assert predicate(), "Задача не перешла в ожидаемое состояние"


def test_cancelled_unaccepted_request_cannot_be_created_later(monkeypatch, tmp_path):
    manager = TaskManager(tmp_path)
    monkeypatch.setattr("app.api.extension.task_manager", manager)
    monkeypatch.setattr("app.api.extension.validate_public_media_url", lambda url: url)
    client = TestClient(app)
    url = "/api/extension/requests/request-abandoned"
    assert client.get(url).status_code == 403
    assert client.get(url, headers=HEADERS).json()["state"] == "missing"
    stopped = client.post(url + "/cancel?only_unaccepted=true", headers=HEADERS)
    assert stopped.json()["state"] == "cancelled"

    # The delayed original POST can arrive after the queue moved on.
    restarted = TaskManager(tmp_path)
    monkeypatch.setattr("app.api.extension.task_manager", restarted)
    late = client.post("/api/extension/download", headers=HEADERS,
                       json={"client_request_id": "request-abandoned", "stream_url": URL})
    assert late.status_code == 409
    assert restarted.active_tasks() == []
    assert not list(tmp_path.glob("*.mp4"))


def test_old_request_cannot_cancel_the_new_owner_of_saved_parts(monkeypatch, tmp_path):
    manager = TaskManager(tmp_path)
    release, second_started = Event(), Event()
    calls = []

    def download(*args, checkpoint, **kwargs):
        calls.append(checkpoint.key)
        part = checkpoint.media_directory / "media.mp4.part"
        if len(calls) == 1:
            part.write_bytes(b"first bytes")
            raise VideoAnalysisError("Соединение прервалось")
        assert part.read_bytes() == b"first bytes"
        second_started.set()
        assert release.wait(3)
        ready = tmp_path / "ready.mp4"
        ready.write_bytes(b"ready")
        checkpoint.discard()
        return ready

    monkeypatch.setattr("app.services.task_manager.download_extension_stream", download)
    old = submit(manager, "request-old")
    until(lambda: old.status == "failed" and old.can_resume)
    new = submit(manager, "request-new")
    try:
        assert second_started.wait(3)
        assert old.task_id != new.task_id
        assert manager.extension_request_state("request-new", cancel=True, only_unaccepted=True)["state"] == "active"
        manager.extension_request_state("request-old", cancel=True)
        until(lambda: manager.extension_request_state("request-old")["state"] == "cancelled")
        assert not new.cancel_event.is_set()
        assert new.download_checkpoint.has_data()
        with pytest.raises(RequestRejected):
            submit(manager, "request-old")
    finally:
        release.set()
    until(lambda: new.status == "completed")
    assert new.files == [tmp_path / "ready.mp4"]


def test_request_stays_running_until_final_receipt_is_written(monkeypatch, tmp_path):
    manager = TaskManager(tmp_path)
    writing, release = Event(), Event()
    write = manager._receipts.write

    def blocked_write(request_id, receipt):
        if receipt.state == "failed":
            writing.set()
            assert release.wait(3)
        write(request_id, receipt)

    def download(*args, **kwargs):
        raise VideoAnalysisError("Соединение прервалось")

    monkeypatch.setattr(manager._receipts, "write", blocked_write)
    monkeypatch.setattr("app.services.task_manager.download_extension_stream", download)
    task = submit(manager, "slow-receipt")
    try:
        assert writing.wait(3)
        assert task.request_running
    finally:
        release.set()
    until(lambda: not task.request_running)
    assert ExtensionReceipts(tmp_path).read(task.task_id).state == "failed"


def test_locked_receipt_is_retried_and_not_cached_as_missing(monkeypatch, tmp_path):
    receipts = ExtensionReceipts(tmp_path)
    entry = QueueEntry(job_id="locked-receipt", title="Ролик", queued_at=1)
    saved = RequestReceipt(state="interrupted", queue_entry=entry)
    receipts.write(entry.job_id, saved)
    target = next(receipts.root.glob("*.json"))
    original_open = Path.open
    blocked = True
    attempts = 0

    def open_receipt(path, *args, **kwargs):
        nonlocal attempts
        if path == target:
            attempts += 1
            if blocked or attempts == 1:
                raise PermissionError("Запись временно занята")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_receipt)
    with pytest.raises(PermissionError):
        receipts.read(entry.job_id)
    assert receipts.queue() == {}
    blocked, attempts = False, 0
    assert receipts.read(entry.job_id) == saved
    assert attempts == 2
    assert receipts.queue() == {entry.job_id: saved}


def test_restart_resumes_interrupted_request_and_recognizes_completed_file(monkeypatch, tmp_path):
    received = Event()
    calls = []

    def download(*args, checkpoint, **kwargs):
        progress, cancel = args[-2:]
        part = checkpoint.media_directory / "media.mp4.part"
        calls.append(checkpoint.key)
        if len(calls) == 1:
            part.write_bytes(b"first bytes")
            received.set()
            assert cancel.wait(3)
            raise DownloadCancelled()
        assert part.read_bytes() == b"first bytes"
        progress("saving", None, "Сохраняем", None)
        ready = tmp_path / "ready.mp4"
        ready.write_bytes(b"ready")
        checkpoint.discard()
        return ready

    monkeypatch.setattr("app.services.task_manager.download_extension_stream", download)
    previous = TaskManager(tmp_path)
    first = submit(previous, "persistent-request")
    assert received.wait(3)
    assert previous.cancel_all() == 1
    until(lambda: not first.request_running)
    assert first.status == "failed" and first.can_resume
    restarted = TaskManager(tmp_path)
    assert restarted.extension_request_state("persistent-request") == {"state": "interrupted", "recoverable": True}
    resumed = submit(restarted, "persistent-request")
    assert resumed.task_id == first.task_id
    until(lambda: not resumed.request_running)
    restored = TaskManager(tmp_path)
    assert restored.extension_request_state("persistent-request")["state"] == "completed"
    assert submit(restored, "persistent-request").files == [tmp_path / "ready.mp4"]
    assert restored.extension_request_state("persistent-request", cancel=True, only_unaccepted=True)["state"] == "completed"
    assert restored.extension_request_state("persistent-request", cancel=True)["state"] == "cancelling"
    until(lambda: restored.extension_request_state("persistent-request")["state"] == "cancelled")
    assert not (tmp_path / "ready.mp4").exists()
    assert len(calls) == 2
    ledger = "".join(path.read_text(encoding="utf-8") for path in (tmp_path / ".streamdock-requests").glob("*.json"))
    assert "temporary" not in ledger and "https://" not in ledger


def test_cancel_during_save_waits_for_worker_then_removes_output_and_parts(monkeypatch, tmp_path):
    ready = tmp_path / "Ролик (2).mp4"
    other = tmp_path / "Ролик.mp4"
    other.write_bytes(b"other download")
    published, release = Event(), Event()

    def download(*args, checkpoint, file_callback, **kwargs):
        args[-2]("saving", None, "Сохраняем", None)
        (checkpoint.media_directory / "media.mp4.part").write_bytes(b"part")
        ready.write_bytes(b"video")
        file_callback(ready)
        published.set()
        assert release.wait(3)
        return ready

    manager = TaskManager(tmp_path)
    monkeypatch.setattr("app.services.task_manager.download_extension_stream", download)
    monkeypatch.setattr("app.api.extension.task_manager", manager)
    client = TestClient(app)
    task = submit(manager, "request-saving")
    try:
        assert published.wait(3)
        url = f"/api/extension/requests/{task.task_id}"
        assert client.post(url + "/cancel", headers=HEADERS).json()["state"] == "cancelling"
        assert task.cancel_event.is_set()
        assert client.get(url, headers=HEADERS).json()["state"] == "cancelling"
        assert ready.is_file()
    finally:
        release.set()
    until(lambda: client.get(url, headers=HEADERS).json()["state"] == "cancelled")
    assert not ready.exists()
    assert not task.download_checkpoint.directory.exists()
    assert other.read_bytes() == b"other download"


def test_cancel_after_restart_removes_owned_partial_download(monkeypatch, tmp_path):
    def download(*args, checkpoint, **kwargs):
        (checkpoint.media_directory / "media.mp4.part").write_bytes(b"part")
        raise VideoAnalysisError("Соединение прервалось")

    manager = TaskManager(tmp_path)
    monkeypatch.setattr("app.services.task_manager.download_extension_stream", download)
    task = submit(manager, "request-partial")
    until(lambda: not task.request_running)
    assert task.can_resume and task.download_checkpoint.has_data()
    restarted = TaskManager(tmp_path)
    assert restarted.extension_request_state(task.task_id, cancel=True)["state"] == "cancelling"
    until(lambda: restarted.extension_request_state(task.task_id)["state"] == "cancelled")
    assert not task.download_checkpoint.directory.exists()
    with pytest.raises(RequestRejected):
        submit(restarted, task.task_id)


@pytest.mark.parametrize("replaced", [False, True])
def test_retry_cancellation_after_restart_preserves_file_ownership(monkeypatch, tmp_path, replaced):
    ready = tmp_path / "ready.mp4"

    def download(*args, **kwargs):
        ready.write_bytes(b"video")
        return ready

    manager = TaskManager(tmp_path)
    monkeypatch.setattr("app.services.task_manager.download_extension_stream", download)
    task = submit(manager, "request-locked")
    until(lambda: not task.request_running)
    assert task.status == "completed"
    monkeypatch.setattr(manager, "_remove_output_files", lambda *args, **kwargs: False)
    manager.extension_request_state(task.task_id, cancel=True)
    until(lambda: manager.extension_request_state(task.task_id)["state"] == "cancel_failed")
    assert ready.is_file()

    restarted = TaskManager(tmp_path)
    assert restarted.extension_request_state(task.task_id)["state"] == "cancel_failed"
    with pytest.raises(RequestRejected):
        submit(restarted, task.task_id)
    if replaced:
        replacement = tmp_path / "different.mp4"
        replacement.write_bytes(b"user file")
        replacement.replace(ready)
    restarted.extension_request_state(task.task_id, cancel=True)
    until(lambda: restarted.extension_request_state(task.task_id)["state"] == "cancelled")
    if replaced:
        assert ready.read_bytes() == b"user file"
    else:
        assert not ready.exists()


def test_crash_during_publish_is_not_automatically_replayed(monkeypatch, tmp_path):
    published, release = Event(), Event()
    calls = []

    def download(*args, checkpoint, **kwargs):
        calls.append(1)
        args[-2]("saving", None, "Сохраняем", None)
        published.set()
        assert release.wait(3)
        raise VideoAnalysisError("Сохранение не подтверждено")

    monkeypatch.setattr("app.services.task_manager.download_extension_stream", download)
    before = TaskManager(tmp_path)
    task = submit(before, "possibly-published")
    try:
        assert published.wait(3)
        restored = TaskManager(tmp_path)
        assert restored.extension_request_state("possibly-published") == {"state": "interrupted", "recoverable": False}
        with pytest.raises(RequestRejected):
            submit(restored, "possibly-published")
        assert calls == [1]
    finally:
        release.set()
    until(lambda: task.status == "failed")
