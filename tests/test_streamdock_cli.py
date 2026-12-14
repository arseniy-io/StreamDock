import json

import pytest

from scripts import streamdock_cli as cli


def test_kinescope_uses_only_advertised_manifest(monkeypatch):
    published = "https://kinescope.io/video/master.m3u8?signature=test-value"
    page = '<script>var playerOptions = ' + json.dumps({
        "playlist": [{"sources": {"hls": {"src": published}}}],
    }) + ';</script>'
    assert cli.published_kinescope_stream(page) == published
    with pytest.raises(cli.CliError):
        cli.published_kinescope_stream(page.replace("https://kinescope.io/", "https://kinescope.io.example/"))
    monkeypatch.setattr(cli, "resolve_kinescope", lambda url: cli.published_kinescope_stream(page))
    assert cli.media_source("https://kinescope.io/short-id") == (published, "https://kinescope.io/short-id", "hls")


@pytest.mark.parametrize("shared", [False, True])
def test_download_uses_shared_queue_when_available(monkeypatch, capsys, shared):
    events = []

    class App:
        def request(self, path, *, method="GET", payload=None):
            if path == "/api/health":
                return {"status": "ok"}
            if path == cli.QUEUE_PATH:
                if shared:
                    return {"jobs": []}
                raise cli.ApiError(404)
            assert path == "/api/extension/download" and method == "POST"
            events.append(("submit", payload["title"]))
            return {"task_id": payload["client_request_id"]}

        def task(self, task_id):
            events.append(("read", task_id))
            return {"task_id": task_id, "status": "completed", "files": [{"name": "out.mp4", "role": "video"}]}

    monkeypatch.setattr(cli, "StreamDock", App)
    assert cli.main(["download", "https://example.com/one.mp4", "https://example.com/two.m3u8", "--prefix", "Эфир"]) == 0
    output = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    expected = [("submit", "Эфир 1"), ("submit", "Эфир 2"),
                ("read", output[0]["task_id"]), ("read", output[1]["task_id"])]
    if not shared:
        expected[1], expected[2] = expected[2], expected[1]
    assert events == expected


def test_missing_post_response_uses_same_task_receipt(monkeypatch, capsys):
    calls = []

    class App:
        def request(self, path, *, method="GET", payload=None):
            calls.append((method, path))
            if path == "/api/health":
                return {"status": "ok"}
            if method == "POST":
                assert payload["client_request_id"] == "saved-id-123"
                raise cli.ConnectionLost("Connection reset")
            return {"state": "active", "task_id": "saved-id-123"}

    monkeypatch.setattr(cli, "StreamDock", App)
    assert cli.main(["download", "https://example.com/media.m3u8?sig=private-value",
                     "--no-wait", "--request-id", "saved-id-123"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"task_id": "saved-id-123"}
    assert "private-value" not in captured.out + captured.err
    assert calls == [("GET", "/api/health"), ("POST", "/api/extension/download"),
                     ("GET", "/api/extension/requests/saved-id-123")]


def test_transcription_error_preserves_successful_video_result(monkeypatch, capsys):
    class App:
        def request(self, path, *, method="GET", payload=None):
            if path == "/api/health":
                return {"status": "ok"}
            if path.endswith("/transcribe"):
                raise cli.ApiError(409, "Файл перемещён")
            return {"task_id": "download-001"}

        def task(self, task_id):
            return {"task_id": task_id, "status": "completed", "files": [{"name": "Урок.mp4"}]}

    monkeypatch.setattr(cli, "StreamDock", App)
    assert cli.main(["download", "https://example.com/one.mp4", "--transcribe"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "completed" and result["files"] == [{"name": "Урок.mp4"}]
    assert result["transcription"]["status"] == "failed"


def test_status_directory_for_restored_file():
    data = {"files": [{"name": "Эфир 1.mp4", "role": "video"}],
            "folder_name": cli.DOWNLOADS_DIR.name}
    assert cli.task_result(data)["directory"] == str(cli.DOWNLOADS_DIR)
    data["folder_name"] = "Ролик Instagram"
    assert cli.task_result(data)["directory"] == str(cli.DOWNLOADS_DIR / "Ролик Instagram")


@pytest.mark.parametrize("command", ["status", "wait"])
def test_first_read_after_restart_returns_restored_file(command, monkeypatch, capsys):
    task_id = "saved-id-123"
    task_path = f"/api/tasks/{task_id}"
    receipt_path = cli.RECEIPT_PATH + task_id
    file = {"name": "Эфир 1.mp4", "size": 1234, "role": "video"}
    calls = []

    def request(self, path, *, method="GET", payload=None):
        assert method == "GET"
        calls.append(path)
        if path == "/api/health":
            return {"status": "ok"}
        if path == receipt_path:
            return {"state": "completed", "task_id": task_id}
        assert path == task_path
        if receipt_path not in calls:
            raise cli.ApiError(404)
        return {"task_id": task_id, "status": "completed", "files": [file],
                "folder_name": cli.DOWNLOADS_DIR.name}

    monkeypatch.setattr(cli.StreamDock, "request", request)
    assert cli.main([command, task_id]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["files"] == [file]
    assert result["directory"] == str(cli.DOWNLOADS_DIR)
    assert calls == ["/api/health", task_path, receipt_path, task_path]


def test_resume_and_cancel_use_the_extension_request(monkeypatch, capsys):
    calls = []

    class App:
        def request(self, path, *, method="GET", payload=None):
            calls.append((method, path))
            return {"state": "active" if method == "GET" else "cancelling"}

    monkeypatch.setattr(cli, "StreamDock", App)
    task_id = "saved-id-123"
    assert cli.main(["resume", task_id, "--no-wait"]) == 0
    assert json.loads(capsys.readouterr().out) == {"task_id": task_id}
    assert cli.main(["cancel", task_id]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "cancelling"
    assert calls == [("GET", "/api/health"), ("POST", f"/api/extension/download/{task_id}/resume"),
                     ("GET", "/api/health"), ("GET", f"/api/extension/requests/{task_id}"),
                     ("POST", f"/api/extension/requests/{task_id}/cancel")]


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    timer = Clock()
    monkeypatch.setattr(cli, "time", timer)
    return timer


@pytest.mark.parametrize("shared", [True, False])
def test_list_keeps_waiting_for_other_tasks_after_timeout(monkeypatch, capsys, clock, shared):
    posted = []

    class App:
        def request(self, path, *, method="GET", payload=None):
            if path == cli.QUEUE_PATH and not shared:
                raise cli.ApiError(404)
            if method == "POST":
                posted.append(payload["client_request_id"])
                return {"task_id": posted[-1]}
            return {}

        def task(self, task_id):
            return {"task_id": task_id, "status": "running" if task_id == posted[0] else "completed"}

    monkeypatch.setattr(cli, "StreamDock", App)
    assert cli.main(["download", "https://example.com/1.mp4", "https://example.com/2.mp4", "--timeout", "1"]) == 1
    results = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert clock.now == 1
    assert [row["task_id"] for row in results] == posted
    assert [row["status"] for row in results] == ["running", "completed"]
    assert results[0]["wait_status"] == "timeout"


def test_transcription_wait_timeout_keeps_actual_task_id_and_video(monkeypatch, capsys, clock):
    class App:
        def request(self, path, *, method="GET", payload=None):
            return {"task_id": "transcript-001" if path.endswith("/transcribe") else "download-001"}

        def task(self, task_id):
            if task_id == "download-001":
                return {"task_id": task_id, "status": "completed", "files": [{"name": "Урок.mp4"}]}
            raise cli.ConnectionLost("Потеряно соединение")

    monkeypatch.setattr(cli, "StreamDock", App)
    assert cli.main(["download", "https://example.com/video.mp4", "--transcribe", "--timeout", "3"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "completed" and result["files"] == [{"name": "Урок.mp4"}]
    assert result["transcription"]["task_id"] == "transcript-001"
    assert result["transcription"]["status"] == "unknown"
    assert result["transcription"]["wait_status"] == "timeout"
    assert clock.now == 3


def test_exhausted_reconnects_report_unknown_once_without_new_submission(monkeypatch, capsys, clock):
    submissions = []

    class App:
        def request(self, path, *, method="GET", payload=None):
            if method == "POST":
                submissions.append(path)
            return {"task_id": "download-001"}

        def task(self, task_id):
            raise cli.ConnectionLost("Потеряно соединение")

    monkeypatch.setattr(cli, "StreamDock", App)
    assert cli.main(["download", "https://example.com/video.mp4"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "unknown" and result["wait_status"] == "unavailable"
    assert result["task_id"] == "download-001" and submissions == ["/api/extension/download"]


@pytest.mark.parametrize("status", ["completed", "running"])
def test_explicit_repeats_wait_for_confirmed_download_result(monkeypatch, capsys, clock, status):
    posted = []

    class App:
        def request(self, path, *, method="GET", payload=None):
            if method == "POST":
                posted.append(payload["title"])
                return {"task_id": payload["client_request_id"]}
            return {}

        def task(self, task_id):
            return {"task_id": task_id, "status": status if len(posted) == 1 else "completed"}

    monkeypatch.setattr(cli, "StreamDock", App)
    url = "https://example.com/1.mp4?token=first"
    assert cli.main(["download", url, url, "https://example.com/2.mp4", "--timeout", "1"]) == int(status != "completed")
    assert posted == (["Видео 1", "Видео 2", "Видео 3"] if status == "completed" else ["Видео 1", "Видео 3"])
    captured = capsys.readouterr()
    assert "token=" not in captured.out + captured.err


def test_queue_respects_interrupted_flag_and_protects_sensitive_text(monkeypatch, capsys):
    class App:
        def request(self, path, *, method="GET", payload=None):
            return {"jobs": [{"title": "Урок /video?sig=example-value", "source_host": "example.com",
                              "queued_at": 1, "can_clear": True, "task": {
                                  "task_id": "download-001", "status": "failed", "interrupted": True,
                                  "error": "Ответ token=example-value&other=1", "message": "API_KEY: example-value",
                              }}]}

    monkeypatch.setattr(cli, "StreamDock", App)
    assert cli.main(["queue"]) == 0
    captured = capsys.readouterr()
    assert "example-value" not in captured.out + captured.err
    assert json.loads(captured.out)["jobs"][0]["status"] == "interrupted"


def test_wait_limits_request_timeout_and_restores_normal_requests(clock):
    timeouts = []

    class Opener:
        def open(self, request, timeout):
            timeouts.append(timeout)
            clock.sleep(timeout)
            raise TimeoutError

    app = cli.StreamDock()
    app.opener = Opener()
    result = cli.wait_for_task(app, "download-001", timeout=1)
    assert result["wait_status"] == "timeout"
    with pytest.raises(cli.ConnectionLost):
        app.request("/api/health")
    assert timeouts == [1, 12]


def test_transcription_without_confirmation_is_not_resubmitted(monkeypatch, capsys):
    posts = []

    class App:
        def request(self, path, *, method="GET", payload=None):
            if method == "POST":
                posts.append(path)
                raise cli.ConnectionLost("Потеряно соединение")
            return {}

    monkeypatch.setattr(cli, "StreamDock", App)
    assert cli.main(["transcribe", "download-001"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "unknown" and result["source_task_id"] == "download-001"
    assert posts == ["/api/extension/download/download-001/transcribe"]


@pytest.mark.parametrize("state", ["active", "cancelled", "cancel_failed", "cancelling"])
def test_missing_download_id_uses_receipt_without_resubmitting(monkeypatch, capsys, state):
    posts = []

    class App:
        def request(self, path, *, method="GET", payload=None):
            if method == "POST":
                posts.append(payload["client_request_id"])
                return {}
            if path == cli.RECEIPT_PATH + "download-001":
                return {"state": state, "task_id": "download-001"}
            return {}

    monkeypatch.setattr(cli, "StreamDock", App)
    rc = cli.main(["download", "https://example.com/video.mp4", "--no-wait", "--request-id", "download-001"])
    assert rc == int(state != "active") and posts == ["download-001"]
    output = capsys.readouterr().out
    if state == "active":
        assert json.loads(output) == {"task_id": "download-001"}
    else:
        assert not output
