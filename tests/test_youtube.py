import socket
from http.cookiejar import CookieJar
from threading import Event
from urllib.request import Request

from fastapi.testclient import TestClient
import pytest
from yt_dlp.utils import DownloadError

from app.main import app
from app.services.downloader import VideoAnalysisError
from app.services.extension_downloader import MediaDnsError, download_extension_stream, validate_public_media_url
from app.services.task_manager import TaskRecord
from app.services.youtube import canonical_youtube_url, set_youtube_session, youtube_session_cookies


CANONICAL_URL = "https://www.youtube.com/watch?v=1TestClip01"


@pytest.mark.parametrize("url", [
    CANONICAL_URL,
    f"{CANONICAL_URL}&list=playlist&index=3&t=10",
    "https://www.youtube.com/shorts/1TestClip01?feature=share",
    "https://m.youtube.com/shorts/1TestClip01/",
    "https://youtu.be/1TestClip01?si=tracking",
    "http://youtube.com/watch?v=1TestClip01",
    "https://music.youtube.com/watch?v=1TestClip01",
])
def test_single_youtube_video_has_one_permanent_url(url):
    assert canonical_youtube_url(url) == CANONICAL_URL


@pytest.mark.parametrize("url", [
    None, "", "https://www.youtube.com/", "https://www.youtube.com/playlist?list=123",
    "https://www.youtube.com/@author/shorts", "https://www.youtube.com/shorts/too_short",
    "https://www.youtube.com/watch?v=1TestClip01/extra",
    "https://youtube.com.evil.test/watch?v=1TestClip01",
    "https://youtube.com@evil.test/watch?v=1TestClip01",
    "https://user:secret@www.youtube.com/watch?v=1TestClip01",
    "https://www.youtube.com:8443/watch?v=1TestClip01",
    "https://www.youtube.com:invalid/watch?v=1TestClip01",
    "ftp://www.youtube.com/watch?v=1TestClip01",
])
def test_youtube_normalization_requires_a_safe_single_video(url):
    assert canonical_youtube_url(url) is None


def missing_dns(*args, **kwargs):
    raise socket.gaierror(11001, "getaddrinfo failed")


@pytest.fixture
def proxy_settings(monkeypatch):
    monkeypatch.setattr("app.services.extension_downloader.socket.getaddrinfo", missing_dns)
    monkeypatch.setattr("app.services.extension_downloader.urllib.request.proxy_bypass", lambda host: False)


@pytest.mark.parametrize("proxy", [
    "http://127.0.0.1:10809", "https://proxy.example:443",
    "socks5h://127.0.0.1:10808", "socks4a://127.0.0.1:10808",
])
def test_youtube_uses_configured_remote_dns_proxy(proxy_settings, monkeypatch, proxy):
    monkeypatch.setattr("app.services.extension_downloader.urllib.request.getproxies", lambda: {"https": proxy})
    assert validate_public_media_url(CANONICAL_URL) == CANONICAL_URL


@pytest.mark.parametrize("settings", [
    {}, {"https": "socks5://127.0.0.1:10808"}, {"https": "__noproxy__"},
    {"https": "http://127.0.0.1:10809", "no": ".youtube.com"},
])
def test_youtube_dns_failure_needs_proxy_with_remote_dns(proxy_settings, monkeypatch, settings):
    monkeypatch.setattr("app.services.extension_downloader.urllib.request.getproxies", lambda: settings)
    with pytest.raises(MediaDnsError):
        validate_public_media_url(CANONICAL_URL)


@pytest.mark.parametrize("url", [
    "https://youtube.com.evil.test/watch?v=1TestClip01",
    "https://www.youtube.com/not-a-video", "https://media.example/video.mp4",
])
def test_youtube_proxy_dns_exception_is_limited_to_known_video_urls(proxy_settings, monkeypatch, url):
    monkeypatch.setattr("app.services.extension_downloader.urllib.request.getproxies",
                        lambda: {"https": "http://127.0.0.1:10809"})
    with pytest.raises(MediaDnsError):
        validate_public_media_url(url)


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "192.168.1.10", "::1"])
def test_youtube_private_dns_answers_remain_blocked(monkeypatch, ip):
    monkeypatch.setattr("app.services.extension_downloader.socket.getaddrinfo",
                        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))])
    monkeypatch.setattr("app.services.extension_downloader.urllib.request.getproxies",
                        lambda: {"https": "http://127.0.0.1:10809"})
    with pytest.raises(ValueError, match="внутреннюю сеть"):
        validate_public_media_url(CANONICAL_URL)


@pytest.mark.parametrize("url", [CANONICAL_URL, "https://www.youtube.com/shorts/1TestClip01?feature=share"])
def test_extension_youtube_task_defers_dns_and_drops_browser_credentials(monkeypatch, url):
    captured = {}

    def unexpected_dns(*args, **kwargs):
        raise AssertionError("DNS must run in the background download")

    def create(stream_url, **options):
        captured.update(url=stream_url, **options)
        return TaskRecord(task_id="youtube-without-api-dns")

    monkeypatch.setattr("app.services.extension_downloader.socket.getaddrinfo", unexpected_dns)
    monkeypatch.setattr("app.api.extension.task_manager.create_extension_download", create)
    response = TestClient(app).post("/api/extension/download", headers={"X-StreamDock-Extension": "1"}, json={
        "stream_url": url, "page_url": url, "stream_kind": "video",
        "request_headers": {"Cookie": "do-not-forward", "Authorization": "do-not-forward"},
    })
    assert response.status_code == 202
    assert response.json()["task_id"] == "youtube-without-api-dns"
    assert captured["url"] == CANONICAL_URL
    assert captured["request_headers"] == {}


def test_extension_youtube_uses_only_the_scoped_session_header(monkeypatch):
    captured = {}

    def create(stream_url, **options):
        captured.update(url=stream_url, **options)
        return TaskRecord(task_id="youtube-session")

    monkeypatch.setattr("app.api.extension.task_manager.create_extension_download", create)
    response = TestClient(app).post("/api/extension/download", headers={
        "X-StreamDock-Extension": "1",
        "X-StreamDock-YouTube-Session": "LOGIN_INFO=login; SAPISID=session; ACCOUNT=unrelated",
    }, json={
        "stream_url": CANONICAL_URL, "page_url": CANONICAL_URL, "stream_kind": "video",
        "request_headers": {"Cookie": "do-not-forward", "Authorization": "do-not-forward"},
    })
    assert response.status_code == 202
    assert captured["request_headers"] == {"Cookie": "LOGIN_INFO=login; SAPISID=session"}


def test_youtube_session_cookie_jar_keeps_credentials_on_youtube_https():
    assert youtube_session_cookies("SAPISID=session") == {}
    cookies = youtube_session_cookies("LOGIN_INFO=login; SAPISID=session; ACCOUNT=unrelated")
    jar = CookieJar()
    set_youtube_session(cookies, jar)
    for url, expected in (
        (CANONICAL_URL, "LOGIN_INFO=login; SAPISID=session"),
        ("http://www.youtube.com/watch", None),
        ("https://rr1.googlevideo.com/videoplayback", None),
        ("https://www.youtube.com.example.org/watch", None),
    ):
        request = Request(url)
        jar.add_cookie_header(request)
        assert request.get_header("Cookie") == expected


def test_youtube_sign_in_requirement_reaches_analysis_and_extension(monkeypatch, tmp_path):
    def reject_request(_loader, _url, **_options):
        raise DownloadError("ERROR: [youtube] 1TestClip01: Sign in to confirm you’re not a bot")

    monkeypatch.setattr("yt_dlp.YoutubeDL.extract_info", reject_request)
    monkeypatch.setattr("app.services.extension_downloader.validate_public_media_url", lambda url: url)
    expected_message = "YouTube отклонил запрос StreamDock и потребовал подтвердить вход"

    response = TestClient(app).post("/api/video/info", json={"url": CANONICAL_URL})
    assert response.status_code == 400
    assert expected_message in response.json()["detail"]

    with pytest.raises(VideoAnalysisError, match=expected_message):
        download_extension_stream(CANONICAL_URL, "Ролик", "video", {}, tmp_path, lambda *_args: None, Event())
    assert not list(tmp_path.iterdir())
