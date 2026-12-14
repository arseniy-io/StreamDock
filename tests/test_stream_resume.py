from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
from threading import Event, Thread
import time

import pytest
import yt_dlp
from fastapi.testclient import TestClient
from yt_dlp.networking.common import Request, Response

from app.main import app
from app.services import kinescope_ranges
from app.services.download_checkpoint import DownloadCheckpoint
from app.services.downloader import DownloadCancelled, FFMPEG_DIRECTORY, VideoAnalysisError
from app.services.extension_downloader import download_extension_stream, probe_media_tracks
from app.services.task_manager import TaskManager


def wait_terminal(manager, task):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if manager.get(task.task_id).status in {"completed", "failed", "cancelled"}:
            return
        time.sleep(.01)
    raise AssertionError("Задача не завершилась")


def make_hls_media(directory, *, video=True, audio=True, single_file=False, video_source="color=c=blue:s=160x90:r=25"):
    if FFMPEG_DIRECTORY is None:
        pytest.skip("Для проверки HLS нужен FFmpeg")
    directory.mkdir(parents=True, exist_ok=True)
    ffmpeg = FFMPEG_DIRECTORY / ("ffmpeg.exe" if (FFMPEG_DIRECTORY / "ffmpeg.exe").exists() else "ffmpeg")
    command = [str(ffmpeg), "-hide_banner", "-loglevel", "error"]
    if video:
        command += ["-f", "lavfi", "-i", video_source]
    if audio:
        command += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100"]
    command += ["-t", "5"]
    if video:
        command += ["-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-sc_threshold", "0"]
    if audio:
        command += ["-c:a", "aac"]
    command += ["-f", "hls", "-hls_time", "1", "-hls_list_size", "0", "-hls_segment_type", "fmp4"]
    if single_file:
        command += ["-hls_flags", "single_file", "-hls_segment_filename", "track.mp4"]
    else:
        command += ["-hls_segment_filename", "segment%d.m4s"]
    subprocess.run([*command, "master.m3u8"], cwd=directory, check=True, capture_output=True, timeout=30)


def test_kinescope_queue_finishes_after_retrying_only_missing_fragment_bytes(monkeypatch, tmp_path):
    source = tmp_path / "source"
    make_hls_media(source, single_file=True, video_source="testsrc2=s=640x360:r=25")
    playlist = (source / "master.m3u8").read_bytes()
    media = (source / "track.mp4").read_bytes()
    interrupted_length, interrupted_start = next(
        (int(length), int(start))
        for length, start in re.findall(rb"(?m)^#EXT-X-BYTERANGE:(\d+)@(\d+)$", playlist)
        if int(length) > kinescope_ranges.SHORT_RANGE_BYTES
    )
    interrupted_end = interrupted_start + interrupted_length - 1
    received_before_disconnect = kinescope_ranges.READ_BLOCK_BYTES
    requested = []
    disconnected = Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/master.m3u8":
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(playlist)))
                self.end_headers()
                self.wfile.write(playlist)
                return
            start, requested_end = map(int, self.headers["Range"].removeprefix("bytes=").split("-"))
            requested.append((start, requested_end))
            end = min(requested_end, len(media) - 1)
            self.send_response(206)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(media)}")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            if start == interrupted_start and not disconnected.is_set():
                self.wfile.write(media[start:start + received_before_disconnect])
                disconnected.set()
                self.close_connection = True
                return
            try:
                self.wfile.write(media[start:end + 1])
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass  # The downloader closes the widened response after the wanted bytes.

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    local_base = f"http://127.0.0.1:{server.server_port}"
    url = "https://kinescope.io/retry-test/master.m3u8"
    manager = TaskManager(tmp_path / "downloads")
    stages = []
    original_update = manager._update
    original_gate = kinescope_ranges._cdn_range
    original_ydl = yt_dlp.YoutubeDL

    def fixture_range(request):
        if request.url == f"{local_base}/track.mp4":
            request = request.copy()
            request.url = "https://edge.example.kinescopecdn.net/track.mp4"
        return original_gate(request)

    def real_downloader(options):
        return original_ydl({**options, "impersonate": None, "proxy": "", "noresizebuffer": True,
                             "buffersize": kinescope_ranges.READ_BLOCK_BYTES})

    def record_update(task_id, stage, progress, message, details=None):
        stages.append(stage)
        original_update(task_id, stage, progress, message, details)

    monkeypatch.setattr(manager, "_update", record_update)
    monkeypatch.setattr(kinescope_ranges, "_cdn_range", fixture_range)
    monkeypatch.setattr("app.services.extension_downloader.validate_public_media_url", lambda _: f"{local_base}/master.m3u8")
    monkeypatch.setattr("app.services.extension_downloader.yt_dlp.YoutubeDL", real_downloader)
    monkeypatch.setattr("app.api.extension.task_manager", manager)
    monkeypatch.setattr("app.api.extension.validate_public_media_url", lambda address: address)
    client = TestClient(app)
    headers = {"X-StreamDock-Extension": "1"}
    task_id = "kinescope-retry-001"
    try:
        response = client.post("/api/extension/download", headers=headers, json={
            "stream_url": url, "title": "Эфир с обрывом", "stream_kind": "hls", "client_request_id": task_id,
        })
        assert response.status_code == 202
        task = manager.get(task_id)
        wait_terminal(manager, task)
        rows = client.get("/api/extension/queue", headers=headers).json()["jobs"]
        assert [(row["job_id"], row["task"]["status"], row["task"]["progress"]) for row in rows] == [
            (task_id, "completed", 100.0),
        ]
        assert (interrupted_start, interrupted_end + kinescope_ranges.RANGE_PADDING_BYTES) in requested
        assert any(start == interrupted_start + received_before_disconnect for start, _ in requested)
        assert sum(start == interrupted_start for start, _ in requested) == 1
        assert "reconnecting" in stages
        assert task.files[0].read_bytes() == media
        assert probe_media_tracks(task.files[0])[:2] == (True, True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.mark.parametrize("workers,separate_tracks,recovery", [
    (1, False, "manual"), (8, False, "manual"), (1, True, "manual"), (8, True, "manual"),
    (3, True, "stream"), (3, True, "fragment"),
])
def test_real_hls_failure_resumes_without_downloading_accepted_fragments(
    monkeypatch, tmp_path, workers, separate_tracks, recovery
):
    """Настоящие yt-dlp, HTTP и FFmpeg: пропавший фрагмент не становится успехом."""
    source = tmp_path / "source"
    if separate_tracks:
        make_hls_media(source / "video", audio=False)
        make_hls_media(source / "audio", video=False)
        (source / "master.m3u8").write_text(
            '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="audio",DEFAULT=YES,AUTOSELECT=YES,URI="audio/master.m3u8"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=200000,RESOLUTION=160x90,CODECS="avc1.42c01e,mp4a.40.2",AUDIO="audio"\nvideo/master.m3u8\n',
            encoding="utf-8")
    else:
        make_hls_media(source)
    broken_fragment = "audio/segment2.m4s" if separate_tracks else "segment2.m4s"
    accepted_fragment = "video/segment0.m4s" if separate_tracks else "segment0.m4s"
    requested = []
    broken = Event()
    broken.set()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            name = self.path.split("?", 1)[0].lstrip("/")
            requested.append(name)
            if name == broken_fragment and broken.is_set():
                if recovery == "fragment":
                    broken.clear()
                self.send_error(503)
                return
            path = source / name
            if not path.resolve().is_relative_to(source.resolve()) or not path.is_file():
                self.send_error(404)
                return
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl" if name.endswith("m3u8") else "video/mp4")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/master.m3u8?token=private-test-token"
    output = tmp_path / "downloads"
    checkpoint = DownloadCheckpoint(output, url)
    original_ydl = yt_dlp.YoutubeDL

    def real_downloader(options):
        assert options["skip_unavailable_fragments"] is False
        assert options["concurrent_fragment_downloads"] == 3
        if recovery != "fragment":
            options = {**options, "retries": 0, "fragment_retries": 0}
        return original_ydl({**options, "concurrent_fragment_downloads": workers, "proxy": ""})

    monkeypatch.setattr("app.services.extension_downloader.validate_public_media_url", lambda value: value)
    monkeypatch.setattr("app.services.extension_downloader.yt_dlp.YoutubeDL", real_downloader)
    monkeypatch.setattr("app.services.extension_downloader.STREAM_RETRY_DELAYS", (.03,) if recovery == "stream" else ())
    updates = []
    try:
        if recovery == "fragment":
            with checkpoint.acquire():
                result = download_extension_stream(url, "Тест", "hls", {}, output,
                                                   lambda *args: updates.append(args), Event(), checkpoint=checkpoint)
            assert probe_media_tracks(result)[:2] == (True, True)
            assert requested.count(broken_fragment) == 2
            assert requested.count(accepted_fragment) == 1
            assert not any(update[0] == "reconnecting" for update in updates)
            assert not checkpoint.directory.exists()
            return

        if recovery == "stream":
            def after_update(*update):
                updates.append(update)
                if update[0] == "reconnecting":
                    assert checkpoint.has_data()
                    assert update[3]["downloaded_bytes"] > 0
                    assert accepted_fragment in requested
                    assert not list(output.glob("*.mp4"))
                    requested.clear()
                    broken.clear()

            with checkpoint.acquire():
                result = download_extension_stream(url, "Тест", "hls", {}, output, after_update, Event(), checkpoint=checkpoint)
            assert probe_media_tracks(result)[:2] == (True, True)
            assert [update[0] for update in updates].count("reconnecting") == 1
            assert accepted_fragment not in requested
            assert not checkpoint.directory.exists()
            return

        with checkpoint.acquire(), pytest.raises(VideoAnalysisError):
            download_extension_stream(url, "Тест", "hls", {}, output,
                                      lambda *args: updates.append(args), Event(), checkpoint=checkpoint)
        assert checkpoint.has_data()
        assert any(checkpoint.media_directory.glob("*.ytdl"))
        assert not list(output.glob("*.mp4"))
        assert not any(update[0] == "completed" for update in updates)
        saved = checkpoint.load_progress()
        assert saved["downloaded_bytes"] > 0
        assert "private-test-token" not in (checkpoint.directory / "progress.json").read_text()
        first_requests = Counter(requested)
        requested.clear()
        broken.clear()
        # Новый объект, как после перезапуска процесса. Имя видео тоже изменилось.
        recovered = DownloadCheckpoint(output, url)
        with recovered.acquire():
            result = download_extension_stream(url, "Новое имя", "hls", {}, output,
                                               lambda *args: updates.append(args), Event(), checkpoint=recovered)
        assert result.name == "Новое имя.mp4"
        assert probe_media_tracks(result)[:2] == (True, True)
        assert accepted_fragment not in requested, (first_requests, requested)
        assert not recovered.directory.exists()
        assert updates[-1][0] == "completed"
        assert updates[-1][1] == 100
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.mark.parametrize("workers,stall,stale_index", [
    (1, False, False), (3, False, False), (1, True, False), (3, True, False), (3, True, True),
])
def test_kinescope_restarts_stalled_range_and_preserves_completed_fragments(
    monkeypatch, tmp_path, workers, stall, stale_index
):
    source = tmp_path / "source"
    make_hls_media(source, single_file=True)
    playlist = (source / "master.m3u8").read_text(encoding="utf-8")
    media = (source / "track.mp4").read_bytes()
    ranges = [
        (int(start), int(start) + int(length) - 1)
        for length, start in re.findall(r"^#EXT-X-BYTERANGE:(\d+)@(\d+)$", playlist, re.MULTILINE)
    ]
    accepted, interrupted, completed_out_of_order = ranges[:3]
    initialization = (0, accepted[0] - 1)
    if stale_index:
        # HLS позволяет опускать смещение после первого явного диапазона.
        first_media = f"#EXT-X-BYTERANGE:{accepted[1] - accepted[0] + 1}@{accepted[0]}"
        first, marker, rest = playlist.partition(first_media)
        playlist = first + marker + re.sub(r"(?m)^(#EXT-X-BYTERANGE:\d+)@\d+$", r"\1", rest)
    prefix_size = 2048
    tail = (interrupted[0] + prefix_size, interrupted[1])
    requests = []
    release = Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/master.m3u8":
                data = playlist.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            start, end = map(int, self.headers["Range"].removeprefix("bytes=").split("-"))
            requested_range = (start, end)
            requests.append(requested_range)
            self.send_response(206)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(media)}")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            if stall and requested_range == tail:
                release.wait(5)
                return
            if stall and requested_range == interrupted and requests.count(interrupted) == 1:
                end = start + prefix_size - 1
            self.wfile.write(media[start:end + 1])

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "https://kinescope.io/test/master.m3u8"
    local_url = f"http://127.0.0.1:{server.server_port}/master.m3u8"
    output = tmp_path / "downloads"
    checkpoint = DownloadCheckpoint(output, url)
    original_ydl = yt_dlp.YoutubeDL

    def real_downloader(options):
        return original_ydl({**options, "impersonate": None, "proxy": "", "socket_timeout": 1,
                             "noresizebuffer": True, "retries": 1, "fragment_retries": 0,
                             "retry_sleep_functions": {}, "concurrent_fragment_downloads": workers})

    monkeypatch.setattr("app.services.extension_downloader.validate_public_media_url", lambda value: local_url)
    monkeypatch.setattr("app.services.extension_downloader.yt_dlp.YoutubeDL", real_downloader)
    monkeypatch.setattr("app.services.extension_downloader.STREAM_RETRY_DELAYS", (.03,))
    updates = []

    def on_update(*update):
        updates.append(update[0])
        if update[0] == "reconnecting":
            directory = checkpoint.media_directory
            assert (directory / "media.mp4.part-Frag3.part").stat().st_size == prefix_size
            assert (directory / "media.mp4.part-Frag4").is_file() == (workers > 1)
            assert (directory / "media.mp4.part").stat().st_size == accepted[1] + 1
            state_path = directory / "media.mp4.ytdl"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            assert state["downloader"]["current_fragment"]["index"] == 2
            if stale_index:
                state["downloader"]["current_fragment"]["index"] = 4
                state_path.write_text(json.dumps(state), encoding="utf-8")

    try:
        with checkpoint.acquire():
            result = download_extension_stream(url, "Тест", "hls", {}, output, on_update, Event(), checkpoint=checkpoint)
        assert probe_media_tracks(result)[:2] == (True, True)
        assert result.read_bytes() == media
        assert updates.count("reconnecting") == int(stall)
        assert requests.count(tail) == int(stall)
        assert requests.count(interrupted) == 1 + int(stall)
        assert requests.count(initialization) == requests.count(accepted) == requests.count(completed_out_of_order) == 1
        assert not checkpoint.directory.exists()
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("transient", [False, True])
def test_stream_retries_curl_timeout_but_not_denied_access(monkeypatch, tmp_path, transient):
    calls = []
    cancel = Event()
    checkpoint = DownloadCheckpoint(tmp_path, "https://example.com/master.m3u8")

    class FakeDownloader:
        def __init__(self, _options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            pass

        def add_post_processor(self, *_args, **_kwargs):
            pass

        def extract_info(self, *_args, **_kwargs):
            calls.append(1)
            checkpoint.media_directory.joinpath("media.mp4.part").write_bytes(b"downloaded")
            if transient:
                raise yt_dlp.utils.DownloadError("curl: (28) Operation too slow")
            raise yt_dlp.utils.DownloadError("HTTP Error 403: Forbidden")

    def on_update(stage, *_args):
        if stage == "reconnecting":
            cancel.set()  # A cancellation interrupts even a long wait between attempts.

    monkeypatch.setattr("app.services.extension_downloader.validate_public_media_url", lambda value: value)
    monkeypatch.setattr("app.services.extension_downloader.yt_dlp.YoutubeDL", FakeDownloader)
    with checkpoint.acquire(), pytest.raises(DownloadCancelled if transient else VideoAnalysisError):
        download_extension_stream("https://example.com/master.m3u8", "Тест", "hls", {}, tmp_path,
                                  on_update, cancel, checkpoint=checkpoint)
    assert calls == [1]
    assert cancel.is_set() is transient
    assert checkpoint.has_data() is not transient


@pytest.mark.parametrize("concurrent_failure", [False, True])
def test_kinescope_changed_object_after_reconnect_discards_incompatible_parts(
    tmp_path, monkeypatch, concurrent_failure,
):
    source = "https://kinescope.io/test/master.m3u8"
    checkpoint = DownloadCheckpoint(tmp_path, source)
    original = tmp_path / "lesson.mp4"
    original.write_bytes(b"keep")
    calls = []

    def open_range(self, request):
        calls.append(request.url)
        return Response(BytesIO(b"data"), request.url, {
            "Content-Range": "bytes 0-3/10", "ETag": f'"version-{len(calls)}"',
        }, status=206)

    def download(self, *args, **kwargs):
        request = Request("https://cdn.kinescopecdn.net/object", headers={"Range": "bytes=0-3"})
        try:
            data = self.urlopen(request).read()
        except yt_dlp.utils.DownloadError:
            if concurrent_failure:
                raise yt_dlp.utils.DownloadError("HTTP Error 429: Too Many Requests")
            raise
        checkpoint.media_directory.joinpath("media.mp4.part").write_bytes(data)
        raise yt_dlp.utils.DownloadError("Connection reset")

    monkeypatch.setattr("app.services.extension_downloader.validate_public_media_url", lambda value: value)
    monkeypatch.setattr("app.services.extension_downloader.STREAM_RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(yt_dlp.YoutubeDL, "urlopen", open_range)
    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", download)
    with checkpoint.acquire(), pytest.raises(VideoAnalysisError, match="Kinescope изменил файл"):
        download_extension_stream(source, "lesson", "hls", {}, tmp_path, lambda *_: None, Event(),
                                  checkpoint=checkpoint)
    assert len(calls) == 2
    assert not checkpoint.has_data() and not checkpoint.directory.exists()
    assert original.read_bytes() == b"keep"


def test_checkpoint_is_exclusive_and_different_urls_do_not_share_parts(tmp_path):
    first = DownloadCheckpoint(tmp_path, "https://example.com/video.m3u8?edition=1")
    same = DownloadCheckpoint(tmp_path, "https://example.com/video.m3u8?edition=1")
    other = DownloadCheckpoint(tmp_path, "https://example.com/video.m3u8?edition=2")
    with first.acquire():
        (first.media_directory / "media.mp4.part").write_bytes(b"received")
        with pytest.raises(ValueError, match="уже скачивается"):
            with same.acquire():
                pytest.fail("Две записи в одни части")
    assert same.has_data()
    assert not other.has_data()


def test_youtube_checkpoint_accepts_renewed_access_only_for_identical_track(tmp_path):
    checkpoint = DownloadCheckpoint(tmp_path, "https://www.youtube.com/watch?v=1TestClip01")

    def info(edge, expiry, modified="42"):
        return {
            "id": "1TestClip01", "duration": 120,
            "requested_formats": [{
                "format_id": "137", "vcodec": "avc1", "filesize": 9000,
                "url": f"https://{edge}.googlevideo.com/videoplayback?expire={expiry}&id=media&itag=137&lmt={modified}&clen=9000",
            }],
        }

    with checkpoint.acquire():
        checkpoint.verify_source(info("rr1", 100))
        (checkpoint.media_directory / "media.mp4.part").write_bytes(b"received")
        checkpoint.verify_source(info("rr2", 200))
        with pytest.raises(ValueError, match="Источник или качество"):
            checkpoint.verify_source(info("rr2", 200, modified="43"))
        assert checkpoint.has_data()


def test_kinescope_renews_access_only_for_compatible_tracks(tmp_path):
    old = DownloadCheckpoint(tmp_path, "https://cdn.kinescope.io/video-id/master.m3u8?token=old")
    fresh = DownloadCheckpoint(tmp_path, "https://cdn.kinescope.io/video-id/master.m3u8?token=new")
    other = DownloadCheckpoint(tmp_path, "https://cdn.kinescope.io/other-video/master.m3u8?token=new")
    assert old.key == fresh.key
    assert other.key != old.key
    info = {"id": "master", "duration": 3600, "format_id": "1080", "height": 1080,
            "url": "https://cdn.kinescope.io/video-id/1080/media.m3u8?token=old"}
    with old.acquire():
        old.verify_source(info)
        (old.media_directory / "media.mp4.part").write_bytes(b"received")
    with fresh.acquire():
        fresh.verify_source({**info, "url": info["url"].replace("token=old", "token=new")})
        with pytest.raises(ValueError, match="качество"):
            fresh.verify_source({**info, "height": 720})
    assert old.has_data()
    assert "token=" not in (old.directory / "source.json").read_text()


def test_explicit_cancel_discards_parts_but_shutdown_keeps_them(monkeypatch, tmp_path):
    class FakeYdl:
        def __init__(self, options):
            self.options = options
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def add_post_processor(self, *args, **kwargs):
            pass
        def extract_info(self, *args, **kwargs):
            Path(self.options["outtmpl"].replace("%(ext)s", "mp4.part")).write_bytes(b"received")
            cancel.set()
            raise DownloadCancelled("Остановлено")

    monkeypatch.setattr("app.services.extension_downloader.validate_public_media_url", lambda value: value)
    monkeypatch.setattr("app.services.extension_downloader.yt_dlp.YoutubeDL", FakeYdl)
    for preserve in (False, True):
        checkpoint = DownloadCheckpoint(tmp_path, f"https://example.com/{preserve}.m3u8")
        cancel = Event()
        shutdown = Event()
        if preserve:
            shutdown.set()
        with checkpoint.acquire(), pytest.raises(DownloadCancelled):
            download_extension_stream(f"https://example.com/{preserve}.m3u8", "Видео", "hls", {},
                                      tmp_path, lambda *args: None, cancel,
                                      checkpoint=checkpoint, preserve_on_cancel=shutdown)
        assert checkpoint.has_data() is preserve


def test_manager_retries_same_task_once_and_can_discard_failed_parts(monkeypatch, tmp_path):
    calls = []
    release = Event()

    def fake_download(*args, checkpoint, **kwargs):
        calls.append(checkpoint.key)
        part = checkpoint.media_directory / "media.mp4.part"
        if len(calls) == 1:
            part.write_bytes(b"received")
            raise VideoAnalysisError("Сервер не отвечает")
        assert part.read_bytes() == b"received"
        assert release.wait(3)
        result = tmp_path / "ready.mp4"
        result.write_bytes(b"finished")
        checkpoint.discard()
        return result

    monkeypatch.setattr("app.services.task_manager.download_extension_stream", fake_download)
    manager = TaskManager(tmp_path)
    task = manager.create_extension_download("https://example.com/master.m3u8", title="Видео",
                                             stream_kind="hls", request_headers={})
    wait_terminal(manager, task)
    assert task.can_resume
    assert manager.resume_extension_download(task.task_id) is task
    assert manager.resume_extension_download(task.task_id) is task
    release.set()
    wait_terminal(manager, task)
    assert task.status == "completed"
    assert len(calls) == 2

    calls.clear()
    second = manager.create_extension_download("https://example.com/other.m3u8", title="Другое видео",
                                               stream_kind="hls", request_headers={})
    wait_terminal(manager, second)
    assert second.can_resume
    manager.cancel(second.task_id)
    wait_terminal(manager, second)
    assert second.status == "cancelled"
    assert not second.can_resume
    assert not second.download_checkpoint.directory.exists()


def test_new_manager_uses_parts_saved_by_previous_process(monkeypatch, tmp_path):
    calls = []

    def fake_download(*args, checkpoint, **kwargs):
        part = checkpoint.media_directory / "media.mp4.part"
        calls.append(checkpoint.key)
        if len(calls) == 1:
            part.write_bytes(b"received")
            raise VideoAnalysisError("Обрыв соединения")
        assert part.read_bytes() == b"received"
        ready = tmp_path / "ready.mp4"
        ready.write_bytes(b"finished")
        checkpoint.discard()
        return ready

    monkeypatch.setattr("app.services.task_manager.download_extension_stream", fake_download)
    previous = TaskManager(tmp_path)
    first = previous.create_extension_download("https://example.com/master.m3u8", title="Видео",
                                              stream_kind="hls", request_headers={})
    wait_terminal(previous, first)
    recovered = TaskManager(tmp_path)
    second = recovered.create_extension_download("https://example.com/master.m3u8", title="Переименованное видео",
                                                stream_kind="hls", request_headers={})
    wait_terminal(recovered, second)
    assert second.status == "completed"
    assert calls[0] == calls[1]


def test_shutdown_retains_running_download_and_progress(monkeypatch, tmp_path):
    received = Event()

    class FakeYdl:
        def __init__(self, options):
            self.options = options
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def add_post_processor(self, *args, **kwargs):
            pass
        def extract_info(self, *args, **kwargs):
            Path(self.options["outtmpl"].replace("%(ext)s", "mp4.part")).write_bytes(b"received")
            self.options["progress_hooks"][0]({"status": "downloading", "downloaded_bytes": 8, "total_bytes": 16})
            received.set()
            for _ in range(300):
                self.options["progress_hooks"][0]({"status": "downloading", "downloaded_bytes": 8, "total_bytes": 16})
                time.sleep(.01)
            raise AssertionError("Остановка приложения не дошла до загрузчика")

    monkeypatch.setattr("app.services.extension_downloader.validate_public_media_url", lambda value: value)
    monkeypatch.setattr("app.services.extension_downloader.yt_dlp.YoutubeDL", FakeYdl)
    manager = TaskManager(tmp_path)
    task = manager.create_extension_download("https://example.com/master.m3u8", title="Видео",
                                             stream_kind="hls", request_headers={})
    assert received.wait(3)
    assert manager.cancel_all() == 1
    wait_terminal(manager, task)
    assert task.can_resume
    assert task.download_checkpoint.has_data()
    assert task.download_checkpoint.load_progress()["downloaded_bytes"] == 8


def test_shutdown_after_publish_preserves_the_completed_file(monkeypatch, tmp_path):
    cancel = Event()
    shutdown = Event()
    checkpoint = DownloadCheckpoint(tmp_path, "https://example.com/master.m3u8")

    class FakeYdl:
        def __init__(self, options):
            self.options = options
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def add_post_processor(self, *args, **kwargs):
            pass
        def extract_info(self, *args, **kwargs):
            Path(self.options["outtmpl"].replace("%(ext)s", "mp4")).write_bytes(b"finished-video")

    def completed(stage, *args):
        if stage == "completed":
            shutdown.set()
            cancel.set()

    monkeypatch.setattr("app.services.extension_downloader.validate_public_media_url", lambda value: value)
    monkeypatch.setattr("app.services.extension_downloader.probe_media_tracks", lambda *args: (True, True, None))
    monkeypatch.setattr("app.services.extension_downloader.yt_dlp.YoutubeDL", FakeYdl)
    with checkpoint.acquire():
        result = download_extension_stream("https://example.com/master.m3u8", "Видео", "hls", {},
                                           tmp_path, completed, cancel, checkpoint=checkpoint, preserve_on_cancel=shutdown)
    assert result.read_bytes() == b"finished-video"
    assert not checkpoint.directory.exists()
