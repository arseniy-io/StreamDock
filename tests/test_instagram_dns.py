"""DNS failures use the configured proxy or bounded background fallback."""
import json
from pathlib import Path
import socket
from threading import Event
from unittest.mock import patch

import pytest

from app.services.extension_downloader import MediaDnsError, validate_media_url, validate_public_media_url
from app.services.instagram_process import run_worker
from app.services.downloader import VideoAnalysisError


@pytest.fixture(autouse=True)
def isolated_proxy_settings(monkeypatch):
    monkeypatch.setattr("app.services.extension_downloader.urllib.request.getproxies", lambda: {})
    monkeypatch.setattr("app.services.extension_downloader.urllib.request.proxy_bypass", lambda host: False)


def missing_dns(*args, **kwargs):
    raise socket.gaierror(11001, "getaddrinfo failed")


def test_dns_failure_identifies_hostname_without_request_or_credentials(monkeypatch):
    def missing(*args, **kwargs):
        raise socket.gaierror(11001, "getaddrinfo failed")
    monkeypatch.setattr("app.services.extension_downloader.socket.getaddrinfo", missing)
    with pytest.raises(MediaDnsError, match="Windows.*DNS") as caught:
        validate_public_media_url("https://www.instagram.com/reel/example/?private=value")
    assert caught.value.hostname == "www.instagram.com"
    assert "private" not in str(caught.value)


def test_dns_diagnostic_does_not_relax_private_address_guard(monkeypatch):
    monkeypatch.setattr("app.services.extension_downloader.urllib.request.getproxies",
                        lambda: {"https": "http://127.0.0.1:10809"})
    monkeypatch.setattr("app.services.extension_downloader.socket.getaddrinfo",
                        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(ValueError, match="внутреннюю сеть"):
        validate_public_media_url("https://www.instagram.com/reel/example/")


@pytest.mark.parametrize("url", ["https://www.instagram.com/reel/example/",
                                "https://scontent.cdninstagram.com/video.mp4",
                                "https://video.xx.fbcdn.net/video.mp4"])
@pytest.mark.parametrize("proxy", ["http://127.0.0.1:10809", "https://proxy.example:443",
                                  "socks5h://127.0.0.1:10808", "socks4a://127.0.0.1:10808"])
def test_instagram_dns_failure_can_use_existing_remote_dns_proxy(monkeypatch, url, proxy):
    monkeypatch.setattr("app.services.extension_downloader.socket.getaddrinfo", missing_dns)
    monkeypatch.setattr("app.services.extension_downloader.urllib.request.getproxies", lambda: {"https": proxy})
    assert validate_public_media_url(url) == url


@pytest.mark.parametrize("settings", [{}, {"https": "socks5://127.0.0.1:10808"},
                                     {"https": "__noproxy__"},
                                     {"https": "http://127.0.0.1:10809", "no": ".instagram.com"}])
def test_dns_failure_requires_proxy_that_actually_resolves_target(monkeypatch, settings):
    monkeypatch.setattr("app.services.extension_downloader.socket.getaddrinfo", missing_dns)
    monkeypatch.setattr("app.services.extension_downloader.urllib.request.getproxies", lambda: settings)
    with pytest.raises(MediaDnsError):
        validate_public_media_url("https://www.instagram.com/reel/example/")


@pytest.mark.parametrize("url", ["https://media.example.com/video.mp4",
                                "https://cdninstagram.com.evil.test/video.mp4"])
def test_proxy_dns_exception_does_not_apply_to_arbitrary_hosts(monkeypatch, url):
    monkeypatch.setattr("app.services.extension_downloader.socket.getaddrinfo", missing_dns)
    monkeypatch.setattr("app.services.extension_downloader.urllib.request.getproxies",
                        lambda: {"https": "http://127.0.0.1:10809"})
    with pytest.raises(MediaDnsError):
        validate_public_media_url(url)


@pytest.mark.parametrize("url", ["http://127.0.0.1/video.mp4", "http://[::1]/video.mp4",
                                "https://localhost/video.mp4", "https://media.local/video.mp4",
                                "https://user:secret@scontent.cdninstagram.com/video.mp4",
                                "https://scontent.cdninstagram.com:0/video.mp4"])
def test_offline_validation_still_rejects_unsafe_urls(url):
    with pytest.raises(ValueError):
        validate_media_url(url)


@pytest.mark.parametrize("with_media", [False, True])
def test_extension_creates_instagram_task_without_blocking_on_dns(monkeypatch, with_media):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.services.task_manager import TaskRecord
    captured = {}

    def unexpected_dns(*args, **kwargs):
        raise AssertionError("DNS must run in the worker, after the task is created")

    def create(url, **options):
        captured.update(url=url, **options)
        return TaskRecord(task_id="instagram-without-api-dns")

    monkeypatch.setattr("app.services.extension_downloader.socket.getaddrinfo", unexpected_dns)
    monkeypatch.setattr("app.api.extension.task_manager.create_extension_download", create)
    payload = {"stream_url": "https://www.instagram.com/reel/TestReelA01/",
               "page_url": "https://www.instagram.com/sample.user/reel/TestReelA01/"}
    if with_media:
        payload["instagram_media_url"] = "https://scontent.cdninstagram.com/video.mp4"
    response = TestClient(app).post("/api/extension/download", headers={"X-StreamDock-Extension": "1"}, json=payload)
    assert response.status_code == 202
    assert response.json()["task_id"] == "instagram-without-api-dns"
    assert captured["url"] == payload["stream_url"]
    assert captured["instagram_media_url"] == payload.get("instagram_media_url")


def test_worker_recovers_from_transient_dns_failure(monkeypatch):
    import io
    from app.services import instagram_worker
    from app.config import DOWNLOADS_DIR
    folder = DOWNLOADS_DIR / ".instagram-worker-dns-test"
    payload = {"operation": "download", "url": "https://www.instagram.com/reel/example/",
               "title": "Test", "kind": "video", "headers": {}, "directory": str(folder),
               "options": {}, "include_details": False}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    with patch.object(instagram_worker, "emit") as emit, \
         patch.object(instagram_worker, "time") as clock, \
         patch.object(instagram_worker, "download_extension_stream", side_effect=[
             MediaDnsError("www.instagram.com"), folder / "Видео.mp4"]) as download:
        instagram_worker.main()
    assert download.call_count == 2
    clock.sleep.assert_called_once_with(0.5)
    assert emit.call_args.kwargs == {"type": "result", "result": {"path": str(folder / "Видео.mp4")}}


def test_resume_with_page_media_does_not_block_on_dns(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.services.task_manager import TaskRecord
    captured = {}

    def unexpected_dns(*args, **kwargs):
        raise AssertionError("Resume must defer DNS to the worker")

    def resume(bundle_id, **options):
        captured.update(bundle_id=bundle_id, **options)
        return TaskRecord(task_id="resumed-without-api-dns")

    monkeypatch.setattr("app.services.extension_downloader.socket.getaddrinfo", unexpected_dns)
    monkeypatch.setattr("app.api.tasks.task_manager.resume_instagram_bundle", resume)
    response = TestClient(app).post("/api/tasks/instagram/bundles/test-bundle/resume",
                                   json={"instagram_media_url": "https://scontent.cdninstagram.com/video.mp4"})
    assert response.status_code == 202
    assert captured["media_url"] == "https://scontent.cdninstagram.com/video.mp4"


def test_worker_reports_dns_reason_and_supervisor_preserves_it(monkeypatch):
    import io
    from app.services import instagram_worker
    from app.config import DOWNLOADS_DIR
    folder = DOWNLOADS_DIR / ".instagram-worker-dns-test"
    payload = {"operation": "download", "url": "https://www.instagram.com/reel/example/",
               "title": "Test", "kind": "video", "headers": {}, "directory": str(folder),
               "options": {}, "include_details": False}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    with patch.object(instagram_worker, "emit") as emit, \
         patch.object(instagram_worker, "time") as clock, \
         patch.object(instagram_worker, "download_extension_stream", side_effect=MediaDnsError("www.instagram.com")) as download:
        instagram_worker.main()
    assert download.call_count == 3
    assert clock.sleep.call_count == 2
    message = emit.call_args.kwargs
    assert message["code"] == "dns-resolution-failed"
    assert message["hostname"] == "www.instagram.com"
    import sys
    command = [sys.executable, "-c", "import json;print(json.dumps(" + repr(message) + "))"]
    with pytest.raises(VideoAnalysisError, match="Windows.*DNS"):
        run_worker({}, Event(), seconds=5, worker_command=command)


def test_dns_failure_falls_back_to_page_media_without_account_credentials(monkeypatch, tmp_path):
    from app.services.instagram_downloader import download_instagram_bundle
    calls = []

    def download(url, title, kind, headers, folder, progress, cancel):
        calls.append(url)
        if "www.instagram.com" in url:
            raise VideoAnalysisError(str(MediaDnsError("www.instagram.com")))
        assert "Cookie" not in headers and "Authorization" not in headers
        video = folder / "Видео.mp4"
        video.write_bytes(b"video-with-audio")
        return video

    monkeypatch.setattr("app.services.instagram_downloader.download_extension_stream", download)
    monkeypatch.setattr("app.services.instagram_downloader.probe_saved_media", lambda *a: {"duration_seconds": 10})
    url = "https://www.instagram.com/reel/TestReelA01/"
    media = "https://scontent.cdninstagram.com/video.mp4"
    files = download_instagram_bundle(url, "Instagram", {"Cookie": "private", "Authorization": "private"},
                                     tmp_path, lambda *a: None, Event(), media_url=media)
    assert calls == [url, media]
    assert any(path.name == "Видео.mp4" and path.is_file() for path in files)
