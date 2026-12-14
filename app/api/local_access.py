"""Проверка адреса локального приложения до чтения тела запроса."""
import re

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import APP_HOST


_EXTENSION_ORIGIN = re.compile(r"chrome-extension://[a-p]{32}")


async def validation_error_response(_request: Request, exc: RequestValidationError) -> JSONResponse:
    # Не возвращаем введённое значение или полный запрос, в котором могут быть
    # текст транскрибации, временный адрес и заголовки доступа к потоку.
    errors = []
    for error in exc.errors():
        location = error.get("loc", ())
        # Вложенные ключи словарей задаёт клиент, оставляем только имя поля схемы.
        field = location[1] if len(location) >= 2 and error["type"] != "extra_forbidden" else None
        message = {
            "url": "Проверьте ссылку на видео",
            "stream_url": "Проверьте адрес видеопотока",
            "request_headers": "Не удалось принять данные доступа к видео. Обновите страницу ролика",
            "height": "Проверьте выбранное качество видео",
            "formats": "Выберите формат транскрибации",
        }.get(field, "Проверьте введённые данные")
        errors.append({"loc": location[:2] if field is not None else location[:1],
                       "msg": message, "type": error["type"]})
    return JSONResponse(status_code=422, content={"detail": errors})


def _allowed_request(request: Request) -> bool:
    # Адрес слушающего сокета определяет сервер. Заголовки переадресации
    # запроса не используются для выбора допустимого имени или порта.
    address, port = request.scope.get("server") or (APP_HOST, 80)
    names = {APP_HOST, "localhost", address}
    allowed = {f"{name}:{port}" for name in names}
    if port == 80:
        allowed.update(names)
    hosts = request.headers.getlist("host")
    if len(hosts) != 1 or hosts[0].lower() not in allowed:
        return False
    origins = request.headers.getlist("origin")
    if not origins:
        # CLI и локальные помощники не передают Origin.
        return request.method in {"GET", "HEAD"} or request.headers.get("sec-fetch-site") != "cross-site"
    if len(origins) != 1:
        return False
    origin = origins[0].lower()
    return origin == f"http://{hosts[0].lower()}" or bool(_EXTENSION_ORIGIN.fullmatch(origin))


class LocalAccessMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not _allowed_request(Request(scope)):
            response = JSONResponse(
                {"detail": "Запрос доступен только локальному приложению и расширению StreamDock"},
                status_code=403,
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)
