import os
import subprocess
import sys
import time
from pathlib import Path
from threading import Event, Timer

import pytest

from app.services.downloader import DownloadCancelled, VideoAnalysisError
from app.services.instagram_downloader import _media_command
from app.services.instagram_process import cleanup_owned_directory, run_worker
from app.services.instagram_worker import image_extension


def test_worker_deadline_stops_actual_process_and_forbids_late_file(tmp_path):
    late = tmp_path / "late.txt"
    code = "import sys,time,pathlib; sys.stdin.readline(); time.sleep(1); pathlib.Path(sys.argv[1]).write_text('late')"
    started = time.monotonic()
    with pytest.raises(VideoAnalysisError, match="время"):
        run_worker({}, Event(), seconds=0.15, worker_command=[sys.executable, "-c", code, str(late)])
    assert time.monotonic() - started < 5
    time.sleep(1.1)
    assert not late.exists()


def test_actual_ffmpeg_style_process_observes_cancel_and_leaves_no_late_result(tmp_path):
    late = tmp_path / "late.txt"
    cancel = Event()
    timer = Timer(0.2, cancel.set)
    timer.start()
    code = "import time,pathlib,sys; time.sleep(1); pathlib.Path(sys.argv[1]).write_text('late')"
    with pytest.raises(DownloadCancelled):
        _media_command([sys.executable, "-c", code, str(late)], cancel, 20)
    timer.join()
    time.sleep(1.1)
    assert not late.exists()


def test_worker_callback_failure_is_optional_and_cancel_is_not_suppressed():
    import json
    source = {"canonical_url": "https://www.instagram.com/reel/ABC/", "shortcode": "ABC", "fields": {}}
    command = [sys.executable, "-c", "import json,sys; sys.stdin.readline(); print(json.dumps(" + repr({"type": "metadata", "details": source}) + "), flush=True); print(json.dumps({'type':'result','result':{'ok':True}}), flush=True)"]
    updates = []
    def failed_callback(raw):
        raise ValueError("Optional error")
    result = run_worker({}, Event(), seconds=5, metadata=failed_callback, progress=lambda *args: updates.append(args), worker_command=command)
    assert result == {"ok": True}
    assert any(item[0] == "details" for item in updates)
    def cancelled_callback(raw):
        raise DownloadCancelled("Отмена")
    with pytest.raises(DownloadCancelled):
        run_worker({}, Event(), seconds=5, metadata=cancelled_callback, worker_command=command)


def test_cleanup_deadline_and_path_boundary(monkeypatch, tmp_path):
    folder = tmp_path / ".instagram-worker-test"
    folder.mkdir()
    (folder / "own.txt").write_text("own")
    outside = tmp_path / "other"
    outside.mkdir()
    with pytest.raises(ValueError):
        cleanup_owned_directory(outside, tmp_path)
    def locked(*a, **k):
        raise PermissionError("locked")
    monkeypatch.setattr("app.services.instagram_process.shutil.rmtree", locked)
    started = time.monotonic()
    with pytest.raises(VideoAnalysisError, match="временные"):
        cleanup_owned_directory(folder, tmp_path, seconds=0.1)
    assert time.monotonic() - started < 1
    assert outside.exists()


@pytest.mark.parametrize("data,extension", [(b"\xff\xd8\xffmore", ".jpg"), (b"\x89PNG\r\n\x1a\nmore", ".png"),
    (b"RIFFxxxxWEBPmore", ".webp"), (b"GIF89amore", ".gif")])
def test_cover_uses_actual_format(data, extension):
    assert image_extension(data) == extension


def test_cover_rejects_html():
    with pytest.raises(VideoAnalysisError):
        image_extension(b"<html>login required</html>")


def test_instagram_model_queue_has_finite_deadline(monkeypatch):
    from app.services import transcriber
    lock = transcriber._INFERENCE_LOCK
    assert lock.acquire(blocking=False)
    try:
        with pytest.raises(transcriber.TranscriptionError, match="ожидания"):
            transcriber._acquire_inference_slot(lambda *a: None, Event(), timeout_seconds=0.05)
    finally:
        lock.release()


@pytest.mark.skipif(os.name != "nt", reason="Проверка Windows Job Object")
def test_deadline_also_stops_owned_descendant(tmp_path):
    late = tmp_path / "child-late.txt"
    child = [sys.executable, "-c", "import time,pathlib,sys; time.sleep(1); pathlib.Path(sys.argv[1]).write_text('late')", str(late)]
    code = "import subprocess,sys,time; sys.stdin.readline(); subprocess.Popen(" + repr(child) + "); time.sleep(5)"
    with pytest.raises(VideoAnalysisError):
        run_worker({}, Event(), seconds=0.35, worker_command=[sys.executable, "-c", code])
    time.sleep(1.1)
    assert not late.exists()


def test_supported_pre_process_hook_captures_before_media_and_is_optional(monkeypatch, tmp_path):
    import yt_dlp
    from app.services import extension_downloader
    events = []
    real_ydl = yt_dlp.YoutubeDL
    class SimulatedDownload(real_ydl):
        def extract_info(self, url, download=True):
            self.pre_process({"extractor_key": "Instagram", "id": "ABC", "webpage_url": url, "duration": 10})
            events.append("media")
            destination = Path(self.params["outtmpl"]["default"].replace("%(ext)s", "mp4"))
            destination.write_bytes(b"fake-media")
            return {}
    monkeypatch.setattr(extension_downloader.yt_dlp, "YoutubeDL", SimulatedDownload)
    monkeypatch.setattr(extension_downloader, "validate_public_media_url", lambda url: url)
    monkeypatch.setattr(extension_downloader, "probe_media_tracks", lambda _: (True, True, None))
    def capture(info, when):
        assert "media" not in events
        assert when.endswith("+00:00")
        events.append("capture")
    output = extension_downloader.download_extension_stream("https://www.instagram.com/reel/ABC/", "Видео", "video", {},
        tmp_path, lambda *a: None, Event(), metadata_callback=capture)
    assert output.is_file() and events == ["capture", "media"]
    def failed(info, when):
        raise ValueError("optional")
    output = extension_downloader.download_extension_stream("https://www.instagram.com/reel/ABC/", "Видео", "video", {},
        tmp_path, lambda *a: None, Event(), metadata_callback=failed)
    assert output.is_file()
    def cancelled(info, when):
        raise DownloadCancelled("cancel")
    with pytest.raises(DownloadCancelled):
        extension_downloader.download_extension_stream("https://www.instagram.com/reel/ABC/", "Видео", "video", {},
            tmp_path, lambda *a: None, Event(), metadata_callback=cancelled)


def test_worker_unicode_protocol_overrides_windows_codepage(monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "cp1251")
    code = "import sys,json; data=json.loads(sys.stdin.readline()); print(json.dumps({'type':'result','result':data},ensure_ascii=False),flush=True)"
    result = run_worker({"directory": "C:/Рабочий стол/Ролик/Видео", "message": "Русский текст"}, Event(), seconds=5,
                        worker_command=[sys.executable, "-c", code])
    assert result["directory"] == "C:/Рабочий стол/Ролик/Видео"
    assert result["message"] == "Русский текст"


def test_broken_worker_protocol_is_reported_without_waiting_full_deadline():
    code = "import sys,time; sys.stdin.readline(); sys.stdout.buffer.write(b'\\xff\\n'); sys.stdout.buffer.flush(); time.sleep(30)"
    started = time.monotonic()
    with pytest.raises(VideoAnalysisError, match="прочитать"):
        run_worker({}, Event(), seconds=30, worker_command=[sys.executable, "-c", code])
    assert time.monotonic() - started < 5
