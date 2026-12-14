from io import BytesIO
from threading import Event

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.networking.common import Response
from yt_dlp.networking.exceptions import HTTPError, TransportError
from yt_dlp.utils import DownloadError

from app.services import kinescope_hls as hls
from app.services.kinescope_ranges import KinescopeRangeError, kinescope_range_urlopen


CDN = "https://edge.example.kinescopecdn.net/track.mp4"
DATA = b"init11112222333344445555"
PLAYLIST = (
    '#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:4\n'
    f'#EXT-X-MAP:URI="{CDN}",BYTERANGE="4@0"\n'
    + "".join(f'#EXTINF:4,\n#EXT-X-BYTERANGE:4@{offset}\n{CDN}\n' for offset in range(4, len(DATA), 4))
    + '#EXT-X-ENDLIST\n'
)


def fragment(number, start, url=CDN):
    return {"frag_index": number, "url": url, "byte_range": {"start": start, "end": start + 4},
            "decrypt_info": {"METHOD": "NONE"}}


def test_batches_keep_boundaries_indices_and_original_ranges(monkeypatch, tmp_path):
    monkeypatch.setattr(hls, "MAX_BATCH_BYTES", 8)
    parts = [fragment(1, 0), fragment(2, 4), fragment(3, 8), fragment(4, 13),
             fragment(5, 16), fragment(6, 20, CDN + "?another")]
    assert hls._can_batch(parts, str(tmp_path / "video.part"))
    assert [(b["frag_index"], *b["byte_range"].values()) for b in hls._batch_ranges(parts)] == [
        (2, 0, 8), (3, 8, 12), (4, 13, 17), (5, 16, 20), (6, 20, 24),
    ]
    assert parts[0] == fragment(1, 0)
    (tmp_path / "video.part-Frag2.part").write_bytes(b"1")
    assert not hls._can_batch(parts, str(tmp_path / "video.part"))


@pytest.mark.parametrize("change", [
    {"url": "https://example.com/track.mp4"}, {"decrypt_info": {"METHOD": "AES-128"}},
    {"byte_range": {}}, {"byte_range": {"start": 10, "end": 10}},
])
def test_incompatible_tracks_use_the_standard_downloader(change, tmp_path):
    assert not hls._can_batch([fragment(1, 0), {**fragment(2, 4), **change}], str(tmp_path / "video.part"))


def download(path, opener, progress=None, *, retries=0):
    with YoutubeDL({"quiet": True, "no_warnings": True, "noprogress": True,
                    "skip_unavailable_fragments": False, "retries": retries, "fragment_retries": 0,
                    "overwrites": False, "continuedl": True, "concurrent_fragment_downloads": 1}) as ydl:
        ydl.urlopen = kinescope_range_urlopen(opener, strict=True)
        if progress is not None:
            ydl.add_progress_hook(lambda data: progress.append(data.copy()))
        hls.configure_kinescope_hls_resume(ydl)
        result = ydl.dl(str(path), {"url": "https://kinescope.io/test/media.m3u8", "id": "test", "ext": "mp4",
                                    "protocol": "m3u8_native", "hls_media_playlist_data": PLAYLIST,
                                    "http_headers": {}, "vcodec": "avc1", "acodec": "none"})
        assert result[0]
        assert ydl.params["concurrent_fragment_downloads"] == 1


def requested(request):
    assert request.url == CDN
    return tuple(map(int, request.headers["Range"].removeprefix("bytes=").split("-")))


def response(request):
    start, end = requested(request)
    end = min(end, len(DATA) - 1)
    return Response(BytesIO(DATA[start:end + 1]), CDN, {
        "Content-Range": f"bytes {start}-{end}/{len(DATA)}", "Content-Length": str(end - start + 1),
    }, status=206)


def test_hls_download_combines_init_and_content_in_order(monkeypatch, tmp_path):
    monkeypatch.setattr(hls, "MAX_BATCH_BYTES", 8)
    path = tmp_path / "track.mp4"
    calls, progress = [], []

    def open_range(request):
        calls.append(requested(request)[0])
        return response(request)

    download(path, open_range, progress)
    assert sorted(calls) == [0, 8, 16]
    assert path.read_bytes() == DATA
    assert {s["total_bytes"] for s in progress if s["status"] == "downloading"} == {len(DATA)}
    assert list(tmp_path.iterdir()) == [path]


def test_hls_resume_keeps_prefix_and_requests_only_missing_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr(hls, "MAX_BATCH_BYTES", 8)
    path = tmp_path / "track.mp4"
    calls = []

    def open_range(request):
        start, _ = requested(request)
        calls.append(start)
        if start == 8:
            raise TransportError("connection lost")
        return response(request)

    with pytest.raises(DownloadError):
        download(path, open_range)
    assert (tmp_path / "track.mp4.part").read_bytes() == DATA[:8]
    (tmp_path / "track.mp4.part-b8-16-Frag4.part").write_bytes(DATA[8:11])
    completed_last = (tmp_path / "track.mp4.part-b16-24-Frag6").exists()
    calls.clear()
    download(path, open_range)
    assert sorted(calls) == ([11] if completed_last else [11, 16])
    assert path.read_bytes() == DATA
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("fail_again", [False, True])
def test_stalled_tail_has_one_local_retry_without_restarting_the_track(monkeypatch, tmp_path, fail_again):
    monkeypatch.setattr(hls, "MAX_BATCH_BYTES", 8)
    path = tmp_path / "track.mp4"
    (tmp_path / "track.mp4.part").write_bytes(DATA[:8])
    (tmp_path / "track.mp4.part-b8-16-Frag4.part").write_bytes(DATA[8:11])
    (tmp_path / "track.mp4.part-b16-24-Frag6").write_bytes(DATA[16:])
    calls = []

    def open_range(request):
        start, _ = requested(request)
        calls.append(start)
        if start == 11 or fail_again:
            raise TransportError("curl: (28) Operation too slow")
        return response(request)

    if fail_again:
        with pytest.raises(DownloadError, match="Operation too slow"):
            download(path, open_range, retries=1)
        assert not path.exists()
        assert (tmp_path / "track.mp4.part").read_bytes() == DATA[:8]
    else:
        download(path, open_range, retries=1)
        assert path.read_bytes() == DATA
        assert list(tmp_path.iterdir()) == [path]
    assert calls == [11, 11, 8]


def test_progress_includes_saved_out_of_order_blocks_before_track_is_renamed(monkeypatch, tmp_path):
    monkeypatch.setattr(hls, "MAX_BATCH_BYTES", 8)
    path = tmp_path / "track.mp4"
    (tmp_path / "track.mp4.part").write_bytes(DATA[:8])
    (tmp_path / "track.mp4.part-b16-24-Frag6").write_bytes(DATA[16:])
    progress = []
    download(path, response, progress)
    assert path.read_bytes() == DATA
    assert max(p["downloaded_bytes"] for p in progress if p["status"] == "downloading") == len(DATA)


@pytest.mark.parametrize(("filename", "content", "expected_requests"), [
    ("track.mp4.part-Frag2", b"1", [4, 8, 12, 16, 20]),
    ("track.mp4.part-Frag2", b"1111extra", [4, 8, 12, 16, 20]),
    ("track.mp4.part-b4-12-Frag3", b"1111", [4, 12, 20]),
    ("track.mp4.part-b4-12-Frag3.part", b"11112222", [4, 12, 20]),
])
def test_invalid_fragment_on_disk_is_replaced_before_assembly(
    monkeypatch, tmp_path, filename, content, expected_requests,
):
    monkeypatch.setattr(hls, "MAX_BATCH_BYTES", 8)
    path = tmp_path / "track.mp4"
    (tmp_path / "track.mp4.part").write_bytes(DATA[:4])
    (tmp_path / filename).write_bytes(content)
    calls = []

    def open_range(request):
        calls.append(requested(request)[0])
        return response(request)

    download(path, open_range)
    assert sorted(calls) == expected_requests
    assert path.read_bytes() == DATA
    assert list(tmp_path.iterdir()) == [path]


def test_parallel_http_error_cannot_close_a_track_while_earlier_block_is_pending(monkeypatch, tmp_path):
    monkeypatch.setattr(hls, "MAX_BATCH_BYTES", 8)
    path = tmp_path / "track.mp4"
    reported = Event()
    report_retry = hls._ResumableHlsFD.report_retry

    def report(self, *args, **kwargs):
        reported.set()
        return report_retry(self, *args, **kwargs)

    def open_range(request):
        start, _ = requested(request)
        if start == 0:
            assert reported.wait(3)
        if start == 8:
            raise HTTPError(Response(BytesIO(), CDN, {}, status=429))
        return response(request)

    monkeypatch.setattr(hls._ResumableHlsFD, "report_retry", report)
    with pytest.raises(DownloadError, match="429"):
        download(path, open_range)
    assert (tmp_path / "track.mp4.part").read_bytes() == DATA[:8]
    assert not path.exists()
    download(path, response)
    assert path.read_bytes() == DATA


def test_rejected_batch_reverts_to_original_ranges_without_redownloading_prefix(monkeypatch, tmp_path):
    monkeypatch.setattr(hls, "MAX_BATCH_BYTES", 8)
    path = tmp_path / "track.mp4"
    calls = []

    def open_range(request):
        start, end = requested(request)
        calls.append((start, end))
        if start >= 8 and end - start + 1 > 4:
            raise HTTPError(Response(BytesIO(), CDN, {}, status=416))
        return response(request)

    download(path, open_range)
    assert sum(start == 0 for start, _ in calls) == 1
    assert (8, 15) in calls and (8, 11) in calls
    assert path.read_bytes() == DATA


def test_ignored_ranges_cannot_silently_duplicate_the_entire_object(monkeypatch, tmp_path):
    monkeypatch.setattr(hls, "MAX_BATCH_BYTES", 8)
    path = tmp_path / "track.mp4"

    def ignore_range(request):
        return Response(BytesIO(DATA), CDN, {"Content-Length": str(len(DATA))}, status=200)

    with pytest.raises(KinescopeRangeError):
        download(path, ignore_range)
    assert not path.exists()
