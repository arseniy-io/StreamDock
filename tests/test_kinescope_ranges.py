from io import BytesIO

import pytest

from yt_dlp.networking.common import Request, Response
from yt_dlp.networking.exceptions import CertificateVerifyError, HTTPError, IncompleteRead, TransportError
from yt_dlp.utils import DownloadError

from app.services.kinescope_ranges import (
    EXPANDED_RANGE_BYTES, RANGE_PADDING_BYTES, RANGE_TIMEOUT_SECONDS, READ_BLOCK_BYTES, SHORT_RANGE_BYTES,
    kinescope_range_urlopen,
)


CDN = "https://edge.example.kinescopecdn.net/fragment.mp4?a=1&b=2"


class ReadLog(BytesIO):
    def __init__(self, data: bytes, chunk_size: int | None = None):
        super().__init__(data)
        self.calls = []
        self.chunk_size = chunk_size

    def read(self, size=-1):
        self.calls.append(size)
        return super().read(min(size, self.chunk_size) if self.chunk_size is not None else size)


@pytest.mark.parametrize(("start", "length", "total"), [
    (0, 760, 4 * EXPANDED_RANGE_BYTES),
    (500, 11_993, 12_493),
    (2_654_968, 44_051, 78_807_618),
    (760, 503_036, 78_807_618),
])
def test_bounded_widening_preserves_request_and_returns_exact_prefix(start, length, total):
    end = start + length - 1
    requested = Request(CDN, headers={"Range": f"bytes={start}-{end}", "Cookie": "session=test",
                                      "Authorization": "Bearer test", "Accept-Encoding": "gzip"},
                        proxies={"https": "http://127.0.0.1:8888"}, extensions={"timeout": 20})
    sent_end = start + EXPANDED_RANGE_BYTES - 1 if length <= SHORT_RANGE_BYTES else end + RANGE_PADDING_BYTES
    expanded_end = min(sent_end, total - 1)
    network = ReadLog(b"x" * (expanded_end - start + 1), chunk_size=16_384)

    def urlopen(expanded):
        assert expanded is not requested
        assert expanded.url == requested.url
        assert expanded.headers["Range"] == f"bytes={start}-{sent_end}"
        assert expanded.headers["Accept-Encoding"] == "identity"
        assert expanded.headers["Cookie"] == requested.headers["Cookie"]
        assert expanded.headers["Authorization"] == requested.headers["Authorization"]
        assert expanded.proxies == requested.proxies
        assert expanded.extensions == {**requested.extensions, "timeout": RANGE_TIMEOUT_SECONDS}
        return Response(network, CDN, {"Content-Range": f"bytes {start}-{expanded_end}/{total}",
                                       "Content-Length": str(expanded_end - start + 1),
                                       "Content-Encoding": "identity", "Content-Type": "video/mp4"}, status=206)

    response = kinescope_range_urlopen(urlopen)(requested)
    assert not network.closed
    assert network.calls == []
    assert response.url == CDN
    assert response.status == 206
    assert response.headers["Content-Range"] == f"bytes {start}-{end}/{total}"
    assert response.headers["Content-Length"] == str(length)
    assert response.headers["Content-Encoding"] is None
    assert response.headers["Content-Type"] == "video/mp4"
    first = response.read(length)
    assert first + response.read() == b"x" * length
    assert network.closed
    assert network.calls[0] == min(length, READ_BLOCK_BYTES)
    assert all(0 < size <= min(length, READ_BLOCK_BYTES) for size in network.calls)
    assert requested.headers["Range"] == f"bytes={start}-{end}"
    assert requested.headers["Accept-Encoding"] == "gzip"
    assert requested.extensions["timeout"] == 20


@pytest.mark.parametrize("requested", [
    Request(CDN),
    Request(CDN, headers={"Range": "bytes=0-"}),
    Request(CDN, headers={"Range": "bytes=-10"}),
    Request(CDN, headers={"Range": "bytes=0-9,15-20"}),
    Request(CDN, headers={"Range": "bytes=10-9"}),
    Request(CDN, headers={"Range": "bytes=0-9"}, method="HEAD"),
    Request(CDN, headers={"Range": "bytes=0-9"}, method="GET", data=b"test"),
    Request(CDN.replace("https:", "http:"), headers={"Range": "bytes=0-9"}),
    Request(CDN.replace("kinescopecdn.net", "kinescopecdn.net.example"), headers={"Range": "bytes=0-9"}),
    CDN,
])
def test_other_requests_are_passed_through(requested):
    result = object()

    def urlopen(actual):
        assert actual is requested
        return result

    assert kinescope_range_urlopen(urlopen)(requested) is result


@pytest.mark.parametrize(("headers", "status", "url"), [
    ({}, 200, CDN),
    ({}, 206, CDN),
    ({"Content-Range": "bytes 1-30/90"}, 206, CDN),
    ({"Content-Range": "bytes 0-7/8"}, 206, CDN),
    ({"Content-Range": f"bytes 0-{EXPANDED_RANGE_BYTES}/9999999"}, 206, CDN),
    ({"Content-Range": "bytes 0-30/90", "Content-Length": "0"}, 206, CDN),
    ({"Content-Range": "bytes 0-29/90", "Content-Encoding": "br"}, 206, CDN),
    ({"Content-Range": "bytes 0-29/90"}, 206, "https://example.com/video.mp4"),
])
def test_invalid_expanded_response_is_closed_before_fallback(headers, status, url):
    request = Request(CDN, headers={"Range": "bytes=0-9"})
    network = ReadLog(b"x" * 30)
    result = object()

    def urlopen(actual):
        if actual is request:
            assert network.closed
            assert network.calls == []
            return result
        return Response(network, url, headers, status=status)

    assert kinescope_range_urlopen(urlopen)(request) is result


def test_http_rejection_of_wider_range_falls_back_to_normal_request():
    request = Request(CDN, headers={"Range": "bytes=0-9"})
    error = HTTPError(Response(BytesIO(), CDN, {}, status=403))
    result = object()

    def urlopen(actual):
        if actual is request:
            assert error.response.closed
            return result
        raise error

    assert kinescope_range_urlopen(urlopen)(request) is result


@pytest.mark.parametrize("error", [
    IncompleteRead(0), CertificateVerifyError("certificate verification failed"),
    HTTPError(Response(BytesIO(), CDN, {}, status=503)),
])
def test_retryable_open_error_or_invalid_certificate_does_not_trigger_exact_request(error):
    request = Request(CDN, headers={"Range": "bytes=0-9"}, extensions={"timeout": 2})

    def urlopen(actual):
        assert actual is not request
        assert actual.extensions["timeout"] == 2
        raise error

    with pytest.raises(type(error)):
        kinescope_range_urlopen(urlopen)(request)


def test_premature_end_delivers_available_bytes_then_reports_network_failure():
    request = Request(CDN, headers={"Range": "bytes=0-9"})
    network = ReadLog(b"xxx")

    def urlopen(actual):
        assert actual is not request
        return Response(network, CDN, {"Content-Range": "bytes 0-29/90", "Content-Length": "30"}, status=206)

    response = kinescope_range_urlopen(urlopen)(request)
    assert response.read(10) == b"xxx"
    with pytest.raises(TransportError, match="Incomplete read"):
        response.read(10)
    assert network.closed


@pytest.mark.parametrize(("total", "tag"), [(91, '"v1"'), (90, '"v2"')])
def test_strict_ranges_reject_a_changed_object_even_after_an_exact_fallback(total, tag):
    streams = []

    def urlopen(request):
        bounds = request.headers["Range"]
        if bounds.startswith("bytes=10-") and bounds != "bytes=10-19":
            raise HTTPError(Response(BytesIO(), CDN, {}, status=416))
        first = bounds.startswith("bytes=0-")
        stream = BytesIO(b"x" * 10)
        streams.append(stream)
        return Response(stream, CDN, {
            "Content-Range": "bytes 0-9/90" if first else f"bytes 10-19/{total}",
            "ETag": '"v1"' if first else tag,
        }, status=206)

    read_range = kinescope_range_urlopen(urlopen, strict=True)
    assert read_range(Request(CDN, headers={"Range": "bytes=0-9"})).read() == b"x" * 10
    with pytest.raises(DownloadError, match="Source changed"):
        read_range(Request(CDN, headers={"Range": "bytes=10-19"}))
    assert len(streams) == 2 and all(stream.closed for stream in streams)


def test_strict_ranges_keep_independent_objects_and_ignore_weak_tags():
    def urlopen(request):
        first = request.url == CDN
        start = 0 if request.headers["Range"].startswith("bytes=0-") else 10
        return Response(BytesIO(b"x" * 10), request.url, {
            "Content-Range": f"bytes {start}-{start + 9}/{90 if first else 120}",
            "ETag": f'W/"tag-{start}"',
        }, status=206)

    read_range = kinescope_range_urlopen(urlopen, strict=True)
    for url, span in [(CDN, "0-9"), (CDN, "10-19"), (CDN + "&part=2", "0-9")]:
        assert read_range(Request(url, headers={"Range": f"bytes={span}"})).read() == b"x" * 10
