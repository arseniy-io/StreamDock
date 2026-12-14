"""Чтение диапазонов Kinescope CDN без ожидания лишних байтов."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
import re
from threading import Lock
from urllib.parse import urlsplit

from yt_dlp.networking.common import Request, Response
from yt_dlp.networking.exceptions import HTTPError, RequestError, TransportError
from yt_dlp.utils import DownloadError


SHORT_RANGE_BYTES = 64 * 1024
EXPANDED_RANGE_BYTES = 1024 * 1024
RANGE_PADDING_BYTES = 128 * 1024
READ_BLOCK_BYTES = 32 * 1024
RANGE_TIMEOUT_SECONDS = 5
REQUEST_RANGE = re.compile(r"bytes=(\d{1,20})-(\d{1,20})", re.IGNORECASE)
RESPONSE_RANGE = re.compile(r"bytes (\d{1,20})-(\d{1,20})/(\d{1,20})", re.IGNORECASE)
REPLACED_HEADERS = {
    "content-range", "content-length", "content-encoding", "transfer-encoding",
    "content-md5", "content-digest", "digest",
}


class KinescopeRangeError(DownloadError):
    """Сервер не подтвердил точные границы запрошенной части файла."""


def is_kinescope_cdn_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        return (url.scheme == "https" and url.port in {None, 443}
                and url.username is None and url.password is None
                and (host == "kinescopecdn.net" or host.endswith(".kinescopecdn.net")))
    except ValueError:
        return False


def _cdn_range(request: Request) -> tuple[int, int] | None:
    if request.method != "GET" or request.data is not None:
        return None
    match = REQUEST_RANGE.fullmatch(request.headers.get("Range", "").strip())
    if not match:
        return None
    start, end = map(int, match.groups())
    return (start, end) if start <= end and is_kinescope_cdn_url(request.url) else None


def _range_total(response: Response, url: str, start: int, end: int, expanded_end: int) -> int | None:
    if response.status != 206 or response.url != url:
        return None
    if any(value.strip().lower() != "identity" for value in response.headers.get_all("Content-Encoding", [])):
        return None
    ranges = response.headers.get_all("Content-Range", [])
    match = RESPONSE_RANGE.fullmatch(ranges[0].strip()) if len(ranges) == 1 else None
    if not match:
        return None
    actual_start, actual_end, total = map(int, match.groups())
    if actual_start != start or not end <= actual_end <= expanded_end or actual_end >= total:
        return None
    lengths = response.headers.get_all("Content-Length", [])
    if lengths and (len(lengths) != 1 or lengths[0].strip() != str(actual_end - start + 1)):
        return None
    return total


class _RangeResponse(Response):
    def __init__(self, response: Response, start: int, end: int, total: int):
        self._remaining = end - start + 1
        self.object_size = total
        headers = {name: value for name, value in response.headers.items() if name.lower() not in REPLACED_HEADERS}
        headers.update({"Content-Range": f"bytes {start}-{end}/{total}", "Content-Length": str(self._remaining)})
        super().__init__(response, response.url, headers, status=206, extensions=response.extensions.copy())

    def read(self, amt: int | None = None) -> bytes:
        if amt is None or amt < 0:
            return b"".join(iter(lambda: self.read(READ_BLOCK_BYTES), b""))
        if amt == 0 or self._remaining == 0:
            return b""
        self._checkClosed()
        length = min(amt, self._remaining, READ_BLOCK_BYTES)
        try:
            data = self.fp.read(length)
            if not data or len(data) > length:
                raise TransportError(f"Incomplete read of Kinescope fragment ({self._remaining} bytes remaining)")
        except RequestError:
            with suppress(RequestError):
                self.close()
            raise
        self._remaining -= len(data)
        if self._remaining == 0:
            with suppress(RequestError):
                self.close()
        return data


def _range_request(request: Request, start: int, end: int) -> Request:
    ranged = request.copy()
    ranged.headers.update({"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"})
    timeout = ranged.extensions.get("timeout")
    if not timeout or timeout > RANGE_TIMEOUT_SECONDS:
        ranged.extensions["timeout"] = RANGE_TIMEOUT_SECONDS
    return ranged


def _open_expanded_range(urlopen: Callable[..., Response], request: Request, start: int, end: int) -> _RangeResponse | None:
    expanded_end = start + EXPANDED_RANGE_BYTES - 1 if end - start < SHORT_RANGE_BYTES else end + RANGE_PADDING_BYTES
    try:
        response = urlopen(_range_request(request, start, expanded_end))
    except HTTPError as exc:
        with suppress(RequestError):
            exc.close()
        if exc.status in {408, 429, 500, 502, 503, 504}:
            raise
        return None
    except TransportError:
        # HttpFD сохраняет выданные байты и следующий запрос начнёт с их конца.
        raise
    except RequestError:
        return None
    total = _range_total(response, request.url, start, end, expanded_end)
    if total is None:
        with suppress(RequestError):
            response.close()
        return None
    return _RangeResponse(response, start, end, total)


def _open_exact_range(urlopen: Callable[..., Response], request: Request, start: int, end: int) -> _RangeResponse:
    # При HTTP 200 загрузчик мог бы записать весь объект вместо одного участка.
    try:
        response = urlopen(_range_request(request, start, end))
    except HTTPError as exc:
        if exc.status not in {400, 413, 416}:
            raise
        with suppress(RequestError):
            exc.close()
        raise KinescopeRangeError("Kinescope fragment range rejected") from exc
    total = _range_total(response, request.url, start, end, end)
    if total is None:
        with suppress(RequestError):
            response.close()
        raise KinescopeRangeError("Invalid Kinescope fragment range response")
    return _RangeResponse(response, start, end, total)


class KinescopeVersions:
    """Версии объектов одной загрузки, включая автоматические переподключения."""

    def __init__(self) -> None:
        self._objects: dict[str, tuple[int, str | None]] = {}
        self._lock = Lock()
        self.changed = False

    def accept(self, response: _RangeResponse) -> bool:
        # Слабая метка ETag не гарантирует равенства байтов.
        tag = response.headers.get("ETag", "").strip()
        strong_tag = tag if len(tag) >= 2 and tag.startswith('"') and tag.endswith('"') else None
        with self._lock:
            size, previous = self._objects.get(response.url, (response.object_size, None))
            if self.changed or size != response.object_size or (previous and strong_tag and previous != strong_tag):
                self.changed = True
                return False
            self._objects[response.url] = size, previous or strong_tag
            return True


def kinescope_range_urlopen(
    urlopen: Callable[..., Response], *, strict: bool = False, versions: KinescopeVersions | None = None,
) -> Callable[..., Response]:
    """Оборачивает сетевой метод для загрузки с уже распознанного Kinescope."""
    versions = versions or KinescopeVersions()

    def open_request(request) -> Response:
        if not isinstance(request, Request) or (requested := _cdn_range(request)) is None:
            return urlopen(request)
        response = _open_expanded_range(urlopen, request, *requested)
        if not strict:
            return response if response is not None else urlopen(request)
        if response is None:
            response = _open_exact_range(urlopen, request, *requested)

        if versions.accept(response):
            return response
        with suppress(RequestError):
            response.close()
        # Повтор мелкими частями не исправляет смену версии объекта.
        raise DownloadError("Source changed during Kinescope fragment download")

    return open_request
