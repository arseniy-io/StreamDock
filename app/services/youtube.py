"""Постоянные ссылки на отдельные ролики YouTube и Shorts."""
from __future__ import annotations

import re
from http.cookiejar import Cookie, CookieJar
from urllib.parse import parse_qs, urlparse


_YOUTUBE_API_COOKIES = {"SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"}
_YOUTUBE_SESSION_COOKIES = _YOUTUBE_API_COOKIES | {
    "LOGIN_INFO", "SID", "HSID", "SSID", "APISID", "SIDCC",
    "__Secure-1PSID", "__Secure-3PSID", "__Secure-1PSIDCC", "__Secure-3PSIDCC",
    "__Secure-1PSIDTS", "__Secure-3PSIDTS",
}
_COOKIE_VALUE = re.compile(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]+")


def canonical_youtube_url(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = urlparse(value.strip())
        if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
            return None
        if parsed.port not in {None, 80 if parsed.scheme == "http" else 443}:
            return None
        host = (parsed.hostname or "").lower()
        video_id = None
        if host in {"youtu.be", "www.youtu.be"}:
            match = re.fullmatch(r"/([A-Za-z0-9_-]{11})/?", parsed.path)
            video_id = match[1] if match else None
        elif host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
            if parsed.path in {"/watch", "/watch/"}:
                video_id = parse_qs(parsed.query).get("v", [None])[0]
            else:
                match = re.fullmatch(r"/shorts/([A-Za-z0-9_-]{11})/?", parsed.path)
                video_id = match[1] if match else None
        if video_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return f"https://www.youtube.com/watch?v={video_id}"
    except ValueError:
        pass
    return None


def youtube_session_cookies(header: str | None) -> dict[str, str]:
    if not header or len(header) > 8192:
        return {}
    parts = (part.strip().partition("=") for part in header.split(";"))
    cookies = {name: value for name, _, value in parts
               if name in _YOUTUBE_SESSION_COOKIES and _COOKIE_VALUE.fullmatch(value)}
    return cookies if "LOGIN_INFO" in cookies and _YOUTUBE_API_COOKIES.intersection(cookies) else {}


def set_youtube_session(cookies: dict[str, str], jar: CookieJar) -> None:
    # A general Cookie header would also follow requests to the media CDN.
    for name, value in cookies.items():
        jar.set_cookie(Cookie(
            version=0, name=name, value=value, port=None, port_specified=False,
            domain="www.youtube.com", domain_specified=False, domain_initial_dot=False,
            path="/", path_specified=True, secure=True, expires=None, discard=True,
            comment=None, comment_url=None, rest={},
        ))


def youtube_sign_in_error(message: str) -> str | None:
    normalized = message.casefold().replace("’", "'")
    if "[youtube]" in normalized and (
        "sign in to confirm you're not a bot" in normalized
        or "sign in to confirm you are not a bot" in normalized
    ):
        return ("YouTube отклонил запрос StreamDock и потребовал подтвердить вход. "
                "Если включён VPN или прокси, попробуйте другое подключение")
    return None
