from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.downloader import analyze_video, source_name_for_url, validate_video_url
from app.services.instagram_downloader import download_instagram_bundle
from app.services.task_manager import TaskRecord


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/test.actor/reel/TestReelB02/",
    "https://instagram.com/reel/TestReelB02?igsh=tracking",
    "https://m.instagram.com/reels/TestReelB02/",
])
def test_main_field_accepts_instagram_permalink(url):
    assert validate_video_url(url) == "https://www.instagram.com/reel/TestReelB02/"
    assert source_name_for_url(url) == "Instagram"


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/test.actor/reels/", "https://www.instagram.com/reels/audio/123/",
    "https://www.instagram.com/", "https://someone:password@www.instagram.com/reel/TestReelB02/",
])
def test_main_field_explains_how_to_choose_instagram_video(url):
    with pytest.raises(ValueError, match="отдельный ролик Instagram"):
        validate_video_url(url)


def test_main_field_does_not_accept_imitation_instagram_domains():
    with pytest.raises(ValueError, match="не поддерживается"):
        validate_video_url("https://instagram.com.evil.test/reel/ABC/")


def test_instagram_analysis_returns_normal_video_card(monkeypatch):
    captured = {}
    class YoutubeDL:
        def __init__(self, options):
            captured.update(options=options)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download):
            captured.update(url=url, download=download)
            return {"title": "Ролик", "uploader": "Автор", "duration": 56.03,
                    "formats": [{"height": 1280, "width": 720, "ext": "mp4", "vcodec": "avc1", "acodec": "aac"}]}
    monkeypatch.setattr("app.services.downloader.yt_dlp.YoutubeDL", YoutubeDL)
    info = analyze_video("https://www.instagram.com/test.actor/reel/TestReelB02/")
    assert info.source_name == "Instagram"
    assert info.source_url == "https://www.instagram.com/reel/TestReelB02/"
    assert info.default_quality == 1280
    assert info.video_qualities[0].label == "720p"
    assert info.duration_seconds == 56
    assert captured["download"] is False
    assert captured["options"]["playlist_items"] == "1"


def test_instagram_portrait_1080p_is_selected_instead_of_540p(monkeypatch):
    class YoutubeDL:
        def __init__(self, options):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, *args, **kwargs):
            return {"title": "Video by author", "uploader": "author", "formats": [
                {"height": height, "width": width, "ext": "mp4", "vcodec": "avc1", "acodec": "aac"}
                for width, height in [(1080, 1920), (720, 1280), (540, 960), (360, 640)]
            ]}
    monkeypatch.setattr("app.services.downloader.yt_dlp.YoutubeDL", YoutubeDL)
    info = analyze_video("https://www.instagram.com/reel/ABC/")
    assert info.default_quality == 1920
    assert [quality.label for quality in info.video_qualities] == ["1080p", "720p", "540p", "360p"]
    assert info.title == "Ролик Instagram от author"


@pytest.fixture
def created_instagram_task(monkeypatch):
    captured = {}
    def create(url, **options):
        captured.update(url=url, **options)
        return TaskRecord(task_id="instagram-from-main")
    monkeypatch.setattr("app.api.tasks.task_manager.create_extension_download", create)
    return captured


def test_video_button_preserves_selected_quality_and_range(created_instagram_task):
    response = TestClient(app).post("/api/tasks/video", json={
        "url": "https://www.instagram.com/test.actor/reel/TestReelB02/", "height": 720,
        "start_seconds": 10, "end_seconds": 20,
    })
    assert response.status_code == 202
    assert created_instagram_task["url"] == "https://www.instagram.com/reel/TestReelB02/"
    assert created_instagram_task["instagram_options"] == {"height": 720, "start_seconds": 10, "end_seconds": 20}


def test_transcription_button_downloads_bundle_with_current_settings(created_instagram_task):
    response = TestClient(app).post("/api/tasks/transcription", json={
        "url": "https://www.instagram.com/test.actor/reel/TestReelB02/", "video_height": 1280,
        "engine": "whisper", "model": "small", "language": "en", "text_source": "speech",
        "formats": ["md", "srt"], "custom_terms": ["Kubernetes"], "include_timestamps": False,
        "start_seconds": 10, "end_seconds": 20,
    })
    assert response.status_code == 202
    assert created_instagram_task["include_transcription"] is True
    options = created_instagram_task["instagram_options"]
    assert options["height"] == 1280
    assert options["start_seconds"] == 10
    assert options["end_seconds"] == 20
    assert options["transcription_options"]["engine"] == "whisper"
    assert options["transcription_options"]["language"] == "en"
    assert options["transcription_options"]["model_name"] == "small"
    assert options["transcription_options"]["formats"] == ("md", "srt")
    assert options["transcription_options"]["custom_terms"] == ("Kubernetes",)
    assert options["transcription_options"]["include_timestamps"] is False
    assert "text_source" not in options["transcription_options"]


def test_instagram_subtitle_only_mode_is_rejected_clearly(created_instagram_task):
    response = TestClient(app).post("/api/tasks/transcription", json={
        "url": "https://www.instagram.com/reel/TestReelB02/", "text_source": "subtitles",
    })
    assert response.status_code == 422
    assert "распознавание речи" in response.json()["detail"]
    assert created_instagram_task == {}


def test_instagram_bundle_honors_settings_and_original_timestamps(monkeypatch, tmp_path):
    captured = {}
    def download(url, title, kind, headers, folder, progress, cancel, **options):
        captured["video"] = options
        file = folder / "Видео.mp4"
        file.write_bytes(b"video")
        return file
    def audio(video, output, cancel):
        output.write_bytes(b"audio")
        return output
    def transcribe(audio, title, folder, progress, cancel, **options):
        captured["text"] = options
        files = [folder / f"текст.{extension}" for extension in options["formats"]]
        for file in files:
            file.write_text("текст", encoding="utf-8")
        return files
    monkeypatch.setattr("app.services.instagram_downloader.download_extension_stream", download)
    monkeypatch.setattr("app.services.instagram_downloader.extract_instagram_audio", audio)
    monkeypatch.setattr("app.services.instagram_downloader.transcribe_local_file", transcribe)
    files = download_instagram_bundle("https://www.instagram.com/reel/ABC/", "Ролик", {}, tmp_path,
        lambda *args: None, Event(), include_transcription=True, height=720, start_seconds=10, end_seconds=20,
        transcription_options={"engine": "whisper", "language": "en", "model_name": "small", "formats": ("srt", "vtt")})
    assert captured["video"] == {"height": 720, "start_seconds": 10, "end_seconds": 20}
    assert captured["text"]["timestamp_offset"] == 10
    assert captured["text"]["formats"] == ("srt", "vtt")
    assert captured["text"]["engine"] == "whisper"
    assert {file.suffix for file in files} == {".mp4", ".md", ".m4a", ".srt", ".vtt"}
