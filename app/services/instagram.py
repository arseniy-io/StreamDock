import re
from urllib.parse import urlparse


def canonical_instagram_url(value: str | None) -> str | None:
    """Привязывает загрузку к одному ролику, а не ко всем видео профиля."""
    if not value:
        return None
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
        "instagram.com", "www.instagram.com", "m.instagram.com",
    } or parsed.username or parsed.password:
        return None
    match = re.fullmatch(r"/(?:[\w.]+/)?(reel|reels|p|tv)/([A-Za-z0-9_-]{1,64})/?", parsed.path)
    if not match or match[2] == "audio":
        return None
    kind = "reel" if match[1] in {"reel", "reels"} else match[1]
    return f"https://www.instagram.com/{kind}/{match[2]}/"


def is_instagram_media_url(value: str) -> bool:
    host = (urlparse(value).hostname or "").lower()
    return any(host == domain or host.endswith(f".{domain}")
               for domain in ("cdninstagram.com", "fbcdn.net"))
