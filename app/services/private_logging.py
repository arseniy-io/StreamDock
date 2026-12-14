"""Убирает из диагностических записей адреса и данные доступа, включая текст исключений."""
import logging
import re


_URL = re.compile(r"""(?i)(?:https?|socks5h?)://[^\s<>"']+""")
_QUERY = re.compile(r"[?&][^\s?&=]+=\S*")
_ACCESS_HEADER = re.compile(
    r"""(?i)(?:\\[nrt]|\b)(?:cookie|set-cookie|authorization|proxy-authorization|x-streamdock-(?:youtube-session|control-token|token))\b["']?\s*[:=][^\r\n]*"""
)
_SECRET = re.compile(
    r"""(?i)(?:\\[nrt]|\b)(?:(?:access[_-]?|refresh[_-]?)?token|api[_-]?key|sig(?:nature)?|session(?:id)?|password|secret)\b["']?\s*[:=][^\r\n]*"""
)
_BEARER = re.compile(r"(?i)\bbearer\s+\S+")


def redact_diagnostics(message: str) -> str:
    message = _ACCESS_HEADER.sub("[заголовок скрыт]", message)
    message = _URL.sub("[адрес скрыт]", message)
    message = _QUERY.sub("[параметры скрыты]", message)
    message = _SECRET.sub("[данные доступа скрыты]", message)
    return _BEARER.sub("[данные доступа скрыты]", message)


class PrivateLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_diagnostics(super().format(record))
