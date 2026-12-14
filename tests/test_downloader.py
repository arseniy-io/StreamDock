from pathlib import Path
from threading import Event

import pytest

from app.config import YTDLP_CONCURRENT_FRAGMENTS
from app.services.downloader import (
    DownloadCancelled,
    VideoAnalysisError,
    YtdlpProgressTracker,
    _apply_download_range,
    build_video_format_selector,
    download_audio,
    download_video,
    format_duration,
    select_audio_options,
    select_subtitle_options,
    select_video_qualities,
    source_name_for_url,
    validate_video_url,
    validate_time_range,
)


@pytest.mark.parametrize("clip", [False, True])
def test_video_only_needs_preliminary_metadata_for_clips(tmp_path, monkeypatch, clip):
    calls = []

    class Downloader:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, *, download):
            calls.append(download)
            if download:
                assert self.options["skip_unavailable_fragments"] is False
                assert ("download_ranges" in self.options) == clip
                path = Path(self.options["outtmpl"].replace("%(ext)s", "webm"))
                path.write_bytes(b"finished")
                path.with_name("media.webm.part-b0-4096-Frag8").write_bytes(b"partial")
            return {"title": "Урок 1.2", "duration": 60}

    monkeypatch.setattr("app.services.downloader.yt_dlp.YoutubeDL", Downloader)
    original = tmp_path / "Урок 1.2.webm"
    original.write_bytes(b"keep")
    options = dict(start_seconds=15, end_seconds=70) if clip else {}
    path = download_video("https://www.youtube.com/watch?v=TestClip002", 720, tmp_path,
                          lambda *_: None, Event(), **options)
    assert calls == ([False, True] if clip else [True])
    assert path.read_bytes() == b"finished" and original.read_bytes() == b"keep"
    if clip:
        assert path.name == f"Урок 1.2 - фрагмент {format_duration(15)}-{format_duration(60)}.webm".replace(":", "_")
    else:
        assert path.name == "Урок 1.2 (2).webm"


@pytest.mark.parametrize("kind", ["video", "audio"])
def test_new_file_appearing_at_save_is_preserved_even_for_unlisted_suffix(tmp_path, monkeypatch, kind):
    extension = "mp4" if kind == "video" else "flac"
    other = tmp_path / f"Урок.{extension}"

    class Downloader:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, *, download):
            Path(self.options["outtmpl"].replace("%(ext)s", extension)).write_bytes(b"finished")
            return {"title": "Урок"}

    def create_other(stage, *_):
        if stage == "saving":
            other.write_bytes(b"existing")

    monkeypatch.setattr("app.services.downloader.yt_dlp.YoutubeDL", Downloader)
    url = "https://www.youtube.com/watch?v=TestClip002"
    if kind == "video":
        saved = download_video(url, 720, tmp_path, create_other, Event())
    else:
        saved = download_audio(url, "original", 192, tmp_path, create_other, Event())
    assert saved.name == f"Урок (2).{extension}" and saved.read_bytes() == b"finished"
    assert other.read_bytes() == b"existing"
    if kind == "audio":
        with pytest.raises(VideoAnalysisError):
            download_audio(url, "mp3", 192, tmp_path, lambda *_: None, Event())
        assert set(tmp_path.iterdir()) == {saved, other}


@pytest.mark.parametrize("replacement", [False, True])
def test_cancel_after_publish_removes_only_the_owned_file(tmp_path, replacement):
    from app.services.downloader import _save_download

    event = Event()
    source = tmp_path / "work.mp4"
    source.write_bytes(b"our file")
    destination = tmp_path / "Видео.mp4"

    def cancel(stage, *_):
        if stage == "completed":
            if replacement:
                destination.rename(tmp_path / "renamed.mp4")
                destination.write_bytes(b"other file")
            event.set()

    with pytest.raises(DownloadCancelled):
        _save_download(source, tmp_path, "Видео", cancel, event)
    if replacement:
        assert destination.read_bytes() == b"other file"
    else:
        assert not destination.exists()


def test_multitrack_progress_is_cumulative_and_never_restarts() -> None:
    tracker = YtdlpProgressTracker()
    video_info = {"format_id": "video", "vcodec": None, "acodec": "none"}
    audio_info = {"format_id": "audio", "vcodec": "none", "acodec": None}

    snapshots = [
        tracker.update(
            {
                "status": "downloading",
                "filename": "lesson.fvideo.mp4",
                "downloaded_bytes": 50,
                "total_bytes": 100,
                "speed": 10,
                "info_dict": video_info,
            }
        ),
        tracker.update(
            {
                "status": "finished",
                "filename": "lesson.fvideo.mp4",
                "downloaded_bytes": 100,
                "total_bytes": 100,
                "info_dict": video_info,
            }
        ),
        tracker.update(
            {
                "status": "downloading",
                "filename": "lesson.faudio.m4a",
                "downloaded_bytes": 1,
                "total_bytes": 20,
                "speed": 2,
                "info_dict": audio_info,
            }
        ),
        tracker.update(
            {
                "status": "finished",
                "filename": "lesson.faudio.m4a",
                "downloaded_bytes": 20,
                "total_bytes": 20,
                "info_dict": audio_info,
            }
        ),
    ]

    progresses = [snapshot.progress for snapshot in snapshots]
    assert progresses == sorted(progresses)
    assert all(progress is not None and progress < 100 for progress in progresses)
    assert snapshots[2].progress > snapshots[1].progress
    assert [snapshot.downloaded_bytes for snapshot in snapshots] == [50, 100, 101, 120]
    assert snapshots[2].total_bytes == 120
    assert snapshots[-1].progress == 99
    assert snapshots[0].track_kind == "video"
    assert snapshots[2].track_kind == "audio"


def test_multitrack_progress_aggregates_parallel_downloader_callbacks() -> None:
    tracker = YtdlpProgressTracker()

    snapshots = [
        tracker.update(
            {
                "status": "downloading",
                "progress_idx": 0,
                "max_progress": 2,
                "downloaded_bytes": 40,
                "total_bytes": 100,
                "info_dict": {"vcodec": "h264", "acodec": "none"},
            }
        ),
        tracker.update(
            {
                "status": "downloading",
                "progress_idx": 1,
                "max_progress": 2,
                "downloaded_bytes": 10,
                "total_bytes": 20,
                "info_dict": {"vcodec": "none", "acodec": "aac"},
            }
        ),
        tracker.update(
            {
                "status": "finished",
                "progress_idx": 0,
                "max_progress": 2,
                "downloaded_bytes": 100,
                "total_bytes": 100,
                "info_dict": {"vcodec": "h264", "acodec": "none"},
            }
        ),
        tracker.update(
            {
                "status": "finished",
                "progress_idx": 1,
                "max_progress": 2,
                "downloaded_bytes": 20,
                "total_bytes": 20,
                "info_dict": {"vcodec": "none", "acodec": "aac"},
            }
        ),
    ]

    progresses = [snapshot.progress for snapshot in snapshots]
    assert progresses == sorted(progresses)
    assert snapshots[0].total_bytes == 111
    assert snapshots[-1].downloaded_bytes == 120
    assert snapshots[-1].total_bytes == 120
    assert snapshots[-1].progress == 99


def test_download_progress_does_not_move_backwards_during_retry() -> None:
    tracker = YtdlpProgressTracker()
    info = {"format_id": "combined", "vcodec": "h264", "acodec": "aac"}

    before_retry = tracker.update(
        {
            "status": "downloading",
            "filename": "lesson.mp4",
            "downloaded_bytes": 80,
            "total_bytes": 100,
            "speed": 10,
            "eta": 2,
            "info_dict": info,
        }
    )
    after_retry = tracker.update(
        {
            "status": "downloading",
            "filename": "lesson.mp4",
            "downloaded_bytes": 10,
            "total_bytes": 100,
            "speed": 10,
            "eta": 9,
            "info_dict": info,
        }
    )

    assert after_retry.progress == before_retry.progress
    assert after_retry.downloaded_bytes == before_retry.downloaded_bytes
    assert after_retry.eta_seconds == 9


def test_multitrack_progress_uses_fragments_when_current_total_is_unknown() -> None:
    tracker = YtdlpProgressTracker()
    tracker.update(
        {
            "status": "finished",
            "filename": "lesson.fvideo.mp4",
            "downloaded_bytes": 100,
            "total_bytes": 100,
            "info_dict": {"vcodec": "h264", "acodec": "none"},
        }
    )

    audio = tracker.update(
        {
            "status": "downloading",
            "filename": "lesson.faudio.m4a",
            "downloaded_bytes": 20,
            "fragment_index": 5,
            "fragment_count": 10,
            "speed": 2,
            "eta": 5,
            "info_dict": {"vcodec": "none", "acodec": "aac"},
        }
    )

    assert audio.progress == 95
    assert audio.downloaded_bytes == 120
    assert audio.total_bytes is None
    assert audio.eta_seconds == 5


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=abcdefghijk",
        "https://youtu.be/abcdefghijk",
        "http://m.youtube.com/watch?v=abcdefghijk",
        "https://www.youtube.com/shorts/1TestClip01",
        "https://m.youtube.com/shorts/1TestClip01?feature=share",
        "https://rutube.ru/video/abcdefghijk/",
        "https://vkvideo.ru/video-1_2",
        "https://vimeo.com/123456789",
        "https://www.dailymotion.com/video/abc123",
        "https://www.tiktok.com/@author/video/123",
        "https://www.twitch.tv/videos/123",
        "https://soundcloud.com/author/track",
    ],
)
def test_validate_video_url_accepts_youtube(url: str) -> None:
    assert validate_video_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "file:///C:/secret.txt",
        "https://youtube.com.evil.example/video",
        "https://example.com/video",
    ],
)
def test_validate_video_url_rejects_unsafe_or_foreign_urls(url: str) -> None:
    with pytest.raises(ValueError):
        validate_video_url(url)


def test_format_duration() -> None:
    assert format_duration(65) == "01:05"
    assert format_duration(3661) == "01:01:01"
    assert format_duration(None) == "Неизвестно"


def test_source_name_is_derived_from_safe_domain() -> None:
    assert source_name_for_url("https://player.vimeo.com/video/123") == "Vimeo"
    assert source_name_for_url("https://m.youtube.com/watch?v=abc") == "YouTube"


def test_fragment_parallelism_is_fast_but_not_aggressive() -> None:
    assert YTDLP_CONCURRENT_FRAGMENTS == 8


def test_video_selector_prefers_ready_mp4_before_separate_streams() -> None:
    selector = build_video_format_selector(720)

    assert selector.startswith("best[height=720][ext=mp4][vcodec!=none][acodec!=none]/")
    assert "bestvideo[height=720][ext=mp4]+bestaudio[ext=m4a]" in selector


def test_select_video_qualities_removes_duplicates_and_prefers_mp4() -> None:
    formats = [
        {"format_id": "1", "height": 720, "ext": "webm", "vcodec": "vp9", "acodec": "none", "tbr": 900},
        {"format_id": "2", "height": 720, "ext": "mp4", "vcodec": "avc1", "acodec": "none", "tbr": 700},
        {"format_id": "3", "height": 360, "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a", "filesize": 1000},
        {"format_id": "4", "ext": "m4a", "vcodec": "none", "acodec": "mp4a"},
    ]

    qualities = select_video_qualities(formats)

    assert [item.height for item in qualities] == [720, 360]
    assert qualities[0].container == "MP4"
    assert qualities[1].approximate_size == 1000


def test_select_audio_options_keeps_best_bitrate_per_container() -> None:
    formats = [
        {"ext": "m4a", "vcodec": "none", "acodec": "mp4a", "abr": 64},
        {"ext": "m4a", "vcodec": "none", "acodec": "mp4a", "abr": 128},
        {"ext": "webm", "vcodec": "none", "acodec": "opus", "abr": 96},
        {"ext": "mp4", "vcodec": "avc1", "acodec": "mp4a", "abr": 128},
    ]

    options = select_audio_options(formats)

    assert [(item.container, item.bitrate_kbps) for item in options] == [("M4A", 128), ("WEBM", 96)]


def test_select_subtitle_options_prioritizes_russian_manual_track() -> None:
    info = {
        "subtitles": {
            "en": [{"ext": "vtt", "name": "English"}],
            "ru": [{"ext": "vtt", "name": "Русский"}],
        },
        "automatic_captions": {
            "ru": [{"ext": "srt", "name": "Русский автоматически"}],
            "de": [{"ext": "json3", "name": "Deutsch"}],
        },
    }

    options = select_subtitle_options(info)

    assert [(item.language, item.automatic) for item in options] == [
        ("ru", False),
        ("ru", True),
        ("en", False),
    ]


def test_validate_time_range_clamps_end_to_media_duration() -> None:
    assert validate_time_range(10, 90, 60) == (10.0, 60.0)
    assert validate_time_range(None, None, 60) is None


@pytest.mark.parametrize("start,end", [(None, 10), (10, None), (10, 10.2), (80, 90)])
def test_validate_time_range_rejects_invalid_values(start, end) -> None:
    with pytest.raises(ValueError):
        validate_time_range(start, end, 60)


def test_download_range_uses_safe_yt_dlp_callable() -> None:
    options = {}

    _apply_download_range(options, (10.0, 20.0))

    assert list(options["download_ranges"]({}, None)) == [
        {"start_time": 10.0, "end_time": 20.0}
    ]
    assert options["force_keyframes_at_cuts"] is True
