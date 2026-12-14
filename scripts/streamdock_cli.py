"""Команды StreamDock для локального терминала."""
from __future__ import annotations

import argparse
import http.client
import json
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4


if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import APP_HOST, APP_PORT, DOWNLOADS_DIR
from app.services.extension_requests import REQUEST_ID
from app.services.instagram import canonical_instagram_url
from app.services.private_logging import redact_diagnostics as redact
from app.services.youtube import canonical_youtube_url


APP_URL = f"http://{APP_HOST}:{APP_PORT}"
RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}
TERMINAL_STATES = {"completed", "failed", "cancelled", "cancel_failed", "interrupted"}
ACTIVE_STATES = {"pending", "running", "active", "cancelling"}
RECEIPT_PATH = "/api/extension/requests/"
QUEUE_PATH = "/api/extension/queue"
MAX_PAGE_BYTES = 8 * 1024 * 1024


class CliError(Exception):
    pass


class ConnectionLost(CliError):
    pass


class SubmissionUnknown(CliError):
    """Запрос отправлен, но сервер не подтвердил его результат."""


class ApiError(CliError):
    def __init__(self, status: int, detail: str = ""):
        self.status = status
        super().__init__(f"HTTP {status}" + (f". {detail}" if detail else ""))


def safe_text(value: str) -> str:
    return " ".join(redact(value).split())[:400]


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        super().error(safe_text(message))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def kinescope_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        return (parsed.scheme == "https" and parsed.port in {None, 443}
                and parsed.username is None and parsed.password is None
                and (host == "kinescope.io" or host.endswith(".kinescope.io")))
    except ValueError:
        return False


class KinescopeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not kinescope_url(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class StreamDock:
    def __init__(self):
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.wait_deadline: float | None = None

    def request(self, path: str, *, method: str = "GET", payload: dict | None = None):
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = Request(APP_URL + path, data=body, method=method, headers={
            "X-StreamDock-Extension": "1", "Content-Type": "application/json",
        })
        timeout = 12
        if self.wait_deadline is not None:
            timeout = min(timeout, self.wait_deadline - time.monotonic())
            if timeout <= 0:
                raise ConnectionLost("Истекло время ожидания ответа")
        try:
            with self.opener.open(request, timeout=timeout) as response:
                if path == "/api/health" and response.headers.get("X-StreamDock-App") != "1":
                    raise CliError("На локальном порту отвечает другое приложение")
                return json.loads(response.read())
        except HTTPError as exc:
            with exc:
                try:
                    detail = json.loads(exc.read(16_384)).get("detail", "")
                except (AttributeError, ValueError, OSError, http.client.HTTPException):
                    detail = ""
            if isinstance(detail, dict):
                detail = detail.get("message", "")
            raise ApiError(exc.code, safe_text(detail) if isinstance(detail, str) else "") from None
        except (OSError, http.client.HTTPException) as exc:
            raise ConnectionLost("Потеряна связь с локальным StreamDock") from exc
        except ValueError as exc:
            if method == "POST":
                raise SubmissionUnknown("StreamDock не подтвердил результат запроса") from exc
            raise CliError("StreamDock вернул некорректный ответ") from exc

    def task(self, task_id: str) -> dict:
        try:
            task = self.request(f"/api/tasks/{task_id}")
        except ApiError as exc:
            if exc.status != 404:
                raise
            receipt = self.request(RECEIPT_PATH + task_id)
            state = receipt.get("state") if isinstance(receipt, dict) else None
            if not isinstance(state, str):
                raise CliError("Не удалось прочитать состояние запроса") from None
            if state == "missing":
                raise exc
            if receipt.get("task_id") and state in {"active", "completed", "failed"}:
                restored_id = response_task_id(receipt)
                task = self.request(f"/api/tasks/{restored_id}")
            else:
                return {"task_id": task_id, "status": state,
                        "error": receipt.get("error"), "recoverable": receipt.get("recoverable", False)}
        if not isinstance(task, dict):
            raise CliError("Не удалось прочитать состояние задачи")
        if task.get("interrupted"):
            task = {**task, "status": "interrupted"}
        return task


def published_kinescope_stream(page: str) -> str:
    for marker in re.finditer(r"\b(?:var|let|const)\s+playerOptions\s*=\s*(?=\{)", page):
        try:
            options, _ = json.JSONDecoder().raw_decode(page, marker.end())
            sources = options["playlist"][0]["sources"]
        except (ValueError, IndexError, TypeError, KeyError, RecursionError):
            continue
        if not isinstance(sources, dict):
            continue
        for kind in ("hls", "shakahls"):
            source = sources.get(kind)
            url = source.get("src") if isinstance(source, dict) else None
            if isinstance(url, str) and kinescope_url(url) and urlsplit(url).path.lower().endswith(".m3u8"):
                return url
    raise CliError("Kinescope не опубликовал открытый HLS-поток на этой странице")


def resolve_kinescope(url: str) -> str:
    opener = build_opener(KinescopeRedirect())
    request = Request(url, headers={"Accept": "text/html", "User-Agent": "StreamDock"})
    for delay in (1, 3, None):
        try:
            with opener.open(request, timeout=12) as response:
                page = response.read(MAX_PAGE_BYTES + 1)
            if len(page) > MAX_PAGE_BYTES:
                raise CliError("Страница Kinescope слишком большая")
            return published_kinescope_stream(page.decode("utf-8", errors="replace"))
        except HTTPError as exc:
            exc.close()
            if delay is None or exc.code not in RETRYABLE_HTTP:
                raise CliError(f"Страница Kinescope недоступна. HTTP {exc.code}") from None
        except (OSError, http.client.HTTPException) as exc:
            if delay is None:
                raise CliError("Не удалось получить страницу Kinescope после повторных попыток") from exc
        time.sleep(delay)


def media_source(value: str) -> tuple[str, str | None, str]:
    url = value.strip()
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.port == 0 or any(char.isspace() for char in url)):
            raise ValueError
    except ValueError:
        raise CliError("Введите полный HTTP- или HTTPS-адрес видео") from None

    canonical = canonical_youtube_url(url) or canonical_instagram_url(url)
    if canonical:
        return canonical, None, "video"

    suffix = Path(parsed.path).suffix.lower()
    if suffix == ".m3u8":
        return url, None, "hls"
    if suffix == ".mpd":
        return url, None, "dash"
    if suffix in {".mp4", ".m4v", ".webm", ".mkv", ".mov"}:
        return url, None, "video"
    if kinescope_url(url):
        return resolve_kinescope(url), url, "hls"
    raise CliError("Укажите отдельный ролик YouTube, Instagram, открытую страницу Kinescope или прямой адрес видео, HLS либо DASH")


def task_id_arg(value: str) -> str:
    if not re.fullmatch(REQUEST_ID, value):
        raise argparse.ArgumentTypeError("Неверный идентификатор задачи")
    return value


def response_task_id(response: dict) -> str:
    task_id = response.get("task_id") if isinstance(response, dict) else None
    if not isinstance(task_id, str) or not re.fullmatch(REQUEST_ID, task_id):
        raise SubmissionUnknown("StreamDock не подтвердил идентификатор задачи")
    return task_id


def enqueue(app: StreamDock, url: str, title: str, request_id: str) -> str:
    stream_url, page_url, stream_kind = media_source(url)
    payload = {"stream_url": stream_url, "page_url": page_url, "stream_kind": stream_kind,
               "title": title, "client_request_id": request_id}
    print(f"{request_id} {safe_text(title)}", file=sys.stderr, flush=True)
    for delay in (2, 4, None):
        try:
            return response_task_id(app.request("/api/extension/download", method="POST", payload=payload))
        except (ConnectionLost, ApiError, SubmissionUnknown) as exc:
            if isinstance(exc, ApiError) and exc.status not in RETRYABLE_HTTP:
                raise
            try:
                receipt = app.request(RECEIPT_PATH + request_id)
            except CliError:
                receipt = {}
            if not isinstance(receipt, dict):
                receipt = {}
            if receipt.get("state") == "cancelled":
                raise CliError(f"Загрузка {request_id} отменена") from None
            if receipt.get("state") in {"cancelling", "cancel_failed"}:
                raise CliError(f"Отмена задачи {request_id} не завершена. Проверьте её командой status") from None
            if receipt.get("task_id"):
                return response_task_id(receipt)
            if delay is None:
                raise SubmissionUnknown(f"Приём задачи {request_id} не подтверждён. Проверьте её командой status") from None
            time.sleep(delay)


def task_result(task: dict) -> dict:
    result = {key: task[key] for key in (
        "task_id", "status", "stage", "progress", "downloaded_bytes", "total_bytes",
        "video_quality", "processed_seconds", "total_seconds",
        "eta_seconds", "speed_bytes_per_second", "can_resume", "recoverable",
    ) if key in task}
    if task.get("interrupted"):
        result["status"] = "interrupted"
    if "folder_name" in task:
        result["folder_name"] = redact(task["folder_name"]) if task["folder_name"] else None
    for key in ("message", "error"):
        if isinstance(task.get(key), str):
            result[key] = safe_text(task[key])
    result["files"] = [{key: redact(item[key]) if key == "name" else item[key]
                        for key in ("name", "size", "role") if key in item}
                       for item in task.get("files", [])]
    if result["files"]:
        folder = result.get("folder_name")
        directory = DOWNLOADS_DIR / folder if folder and folder != DOWNLOADS_DIR.name else DOWNLOADS_DIR
        result["directory"] = str(directory)
    return result


def wait_for_task(app: StreamDock, task_id: str, timeout: int = 0) -> dict:
    app.wait_deadline = time.monotonic() + timeout if timeout else None
    try:
        return _poll_task(app, task_id, app.wait_deadline)
    finally:
        app.wait_deadline = None


def _poll_task(app: StreamDock, task_id: str, deadline: float | None) -> dict:
    def incomplete(reason: str, message: str, task: dict | None = None) -> dict:
        error = safe_text(f"{message}. Проверьте задачу {task_id} командой status")
        print(error, file=sys.stderr, flush=True)
        # Тайм-аут клиента не меняет состояние фоновой задачи.
        result = task_result(task) if task else {"status": "unknown"}
        return {**result, "task_id": task_id, "wait_status": reason, "error": error}

    def pause(seconds: float) -> None:
        if deadline is not None:
            seconds = min(seconds, max(0, deadline - time.monotonic()))
        if seconds:
            time.sleep(seconds)

    last = None
    task = None
    reconnects = 0
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            return incomplete("timeout", "Истекло время ожидания", task)
        try:
            task = app.task(task_id)
        except CliError as exc:
            task = None
            if deadline is not None and time.monotonic() >= deadline:
                return incomplete("timeout", "Истекло время ожидания")
            if not (isinstance(exc, ConnectionLost) or isinstance(exc, ApiError) and exc.status in RETRYABLE_HTTP):
                return incomplete("unavailable", str(exc))
            if reconnects >= 5:
                return incomplete("unavailable", "Связь с приложением потеряна")
            reconnects += 1
            pause(min(2 ** reconnects, 20))
            continue
        reconnects = 0
        status = task.get("status") if isinstance(task, dict) else None
        if not isinstance(status, str):
            return incomplete("unavailable", "Не удалось прочитать состояние задачи")
        if status in TERMINAL_STATES:
            return task_result(task)
        if status not in ACTIVE_STATES:
            return incomplete("unavailable", "Не удалось распознать состояние задачи")
        progress = task.get("progress")
        progress = f" {int(progress)}%" if isinstance(progress, (int, float)) else ""
        label = safe_text(task.get("message") or task.get("stage") or status)
        current = f"{task_id} {label}{progress}"
        if current != last:
            print(current, file=sys.stderr, flush=True)
            last = current
        pause(2)


def emit(result) -> None:
    print(json.dumps(result, ensure_ascii=False), flush=True)


def shared_queue_available(app: StreamDock) -> bool:
    try:
        app.request(QUEUE_PATH)
    except ApiError as exc:
        if exc.status == 404:
            return False
        raise
    return True


def run_queue_command(app: StreamDock, args: argparse.Namespace) -> int:
    try:
        if args.command == "queue":
            response = app.request(QUEUE_PATH)
            emit({"jobs": [{
                **task_result(entry["task"]), "title": safe_text(entry["title"]),
                "source_host": entry["source_host"], "queued_at": entry["queued_at"],
                "can_clear": entry["can_clear"],
            } for entry in response["jobs"]]})
            return 0
        suffix = f"?job_id={args.task_id}" if args.task_id else ""
        response = app.request(f"{QUEUE_PATH}/clear{suffix}", method="POST")
        emit({**response, "errors": {key: safe_text(message) for key, message in response["errors"].items()}})
        return int(bool(response["errors"] or (args.task_id and response["kept_active"])))
    except ApiError as exc:
        if exc.status != 404:
            raise
        raise CliError("Для общей очереди запустите актуальную версию StreamDock") from None


def transcribe_download(app: StreamDock, task_id: str, timeout: int) -> dict:
    try:
        created = app.request(f"/api/extension/download/{task_id}/transcribe", method="POST")
        transcription_id = response_task_id(created)
    except (ConnectionLost, SubmissionUnknown, ApiError) as exc:
        if isinstance(exc, ApiError) and exc.status not in RETRYABLE_HTTP:
            raise
        message = f"Запуск транскрибации не подтверждён. Проверьте активные задачи через status. Загрузка {task_id}"
        print(message, file=sys.stderr, flush=True)
        return {"source_task_id": task_id, "status": "unknown", "wait_status": "unavailable", "error": message}
    return wait_for_task(app, transcription_id, timeout)


def run_download(app: StreamDock, args: argparse.Namespace) -> int:
    urls = args.urls
    if args.url_file is not None:
        with args.url_file.open(encoding="utf-8-sig") as stream:
            urls = [*urls, *(line.strip() for line in stream if line.strip())]
    if not urls:
        raise CliError("Укажите адрес видео или файл со списком адресов")
    multiple = len(urls) > 1
    if multiple and (args.request_id or args.title):
        raise CliError("Для списка задайте общую часть названий через --prefix")
    shared = multiple and shared_queue_available(app)
    if multiple and args.no_wait and not shared:
        raise CliError("Для добавления списка без ожидания запустите актуальную версию StreamDock")
    submit_list = shared and (args.no_wait or len({url.strip() for url in urls}) == len(urls))
    accepted = []
    unconfirmed = set()
    failed = False

    def finish(task_id: str) -> dict:
        nonlocal failed
        result = wait_for_task(app, task_id, args.timeout)
        if result["status"] != "completed":
            failed = True
        elif args.transcribe:
            try:
                result["transcription"] = transcribe_download(app, task_id, args.timeout)
            except CliError as exc:
                # Сохраняем результат загрузки при отказе в запуске распознавания.
                result["transcription"] = {"status": "failed", "error": safe_text(str(exc))}
            failed |= result["transcription"]["status"] != "completed"
        emit(result)
        return result

    for index, url in enumerate(urls, 1):
        url = url.strip()
        title = args.title if args.title is not None else (f"{args.prefix} {index}" if multiple else args.prefix)
        if not title.strip() or len(title) > 240:
            raise CliError("Название должно содержать от 1 до 240 символов")
        if url in unconfirmed:
            print(f"{safe_text(title)}. Повтор пропущен до подтверждения предыдущей загрузки", file=sys.stderr)
            continue
        try:
            task_id = enqueue(app, url, title, args.request_id or str(uuid4()))
        except CliError as exc:
            if not multiple:
                raise
            if isinstance(exc, SubmissionUnknown):
                unconfirmed.add(url)
            print(f"{safe_text(title)}. {safe_text(str(exc))}", file=sys.stderr, flush=True)
            failed = True
            continue
        if args.no_wait:
            emit({"task_id": task_id})
        elif submit_list:
            accepted.append(task_id)
        elif finish(task_id).get("wait_status"):
            unconfirmed.add(url)
    for task_id in accepted:
        finish(task_id)
    return int(failed)


def positive_timeout(value: str) -> int:
    seconds = int(value)
    if seconds < 0:
        raise argparse.ArgumentTypeError("Время ожидания не может быть отрицательным")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    parser = ArgumentParser(prog="streamdock", description="Управление StreamDock через локальный API")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="Запустить локальное приложение в терминале")
    status = commands.add_parser("status", help="Показать состояние приложения или задачи")
    status.add_argument("task_id", type=task_id_arg, nargs="?")
    commands.add_parser("queue", help="Показать общую очередь расширения и CLI")
    clear = commands.add_parser("clear", help="Убрать записи очереди и незавершённые части")
    clear.add_argument("task_id", type=task_id_arg, nargs="?")
    download = commands.add_parser("download", help="Скачать видео со звуком по порядку")
    download.add_argument("urls", nargs="*", metavar="URL")
    download.add_argument("--url-file", type=Path, help="UTF-8 файл с одним адресом в строке")
    download.add_argument("--title", help="Название одного ролика")
    download.add_argument("--prefix", default="Видео", help="Общая часть имён файлов в серии")
    download.add_argument("--request-id", type=task_id_arg, help="Идентификатор для повторной подачи одного запроса")
    mode = download.add_mutually_exclusive_group()
    mode.add_argument("--no-wait", action="store_true", help="Добавить ролики и вернуть идентификаторы")
    mode.add_argument("--transcribe", action="store_true", help="Распознать русскую речь из готового видео")
    transcribe = commands.add_parser("transcribe", help="Расшифровать скачанное видео по идентификатору загрузки")
    wait = commands.add_parser("wait", help="Дождаться результата указанной задачи")
    resume = commands.add_parser("resume", help="Продолжить ранее прерванную загрузку")
    resume.add_argument("--no-wait", action="store_true", help="Запросить продолжение и вернуть идентификатор")
    cancel = commands.add_parser("cancel", help="Отменить загрузку и очистить файлы задачи")
    for command in (wait, resume, cancel, transcribe):
        command.add_argument("task_id", type=task_id_arg)
    for command in (download, wait, resume, transcribe):
        command.add_argument("--timeout", type=positive_timeout, default=0,
                             help="Срок ожидания одной задачи в секундах, 0 означает без ограничения")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    app = StreamDock()
    try:
        if args.command == "serve":
            try:
                health = app.request("/api/health")
            except ConnectionLost as exc:
                if not isinstance(getattr(exc.__cause__, "reason", None), ConnectionRefusedError):
                    raise
                import uvicorn

                uvicorn.run("app.main:app", host=APP_HOST, port=APP_PORT)
            else:
                emit({"status": health.get("status"), "version": health.get("version")})
            return 0
        health = app.request("/api/health")
        if args.command == "status":
            if args.task_id:
                emit(task_result(app.task(args.task_id)))
            else:
                emit({"status": health.get("status"), "version": health.get("version"),
                      "active": [task_result(task) for task in app.request("/api/tasks/active")]})
            return 0
        if args.command == "download":
            return run_download(app, args)
        if args.command == "transcribe":
            result = transcribe_download(app, args.task_id, args.timeout)
            emit(result)
            return int(result["status"] != "completed")
        if args.command in {"queue", "clear"}:
            return run_queue_command(app, args)
        if args.command == "cancel":
            receipt = app.request(RECEIPT_PATH + args.task_id)
            if receipt["state"] == "missing":
                task = app.request(f"/api/tasks/{args.task_id}/cancel", method="POST")
                emit(task_result(task))
                return int(task["status"] == "failed")
            receipt = app.request(RECEIPT_PATH + args.task_id + "/cancel", method="POST")
            emit({"task_id": args.task_id, "status": receipt["state"],
                  "error": safe_text(receipt.get("error") or "") or None})
            return int(receipt["state"] == "cancel_failed")
        if args.command == "resume":
            app.request(f"/api/extension/download/{args.task_id}/resume", method="POST")
            if args.no_wait:
                emit({"task_id": args.task_id})
                return 0
        result = wait_for_task(app, args.task_id, args.timeout)
        emit(result)
        return 0 if result["status"] == "completed" else 1
    except KeyboardInterrupt:
        print("Ожидание прервано. Состояние задачи доступно через status", file=sys.stderr)
        return 130
    except ConnectionLost as exc:
        print(f"{exc}. Запустите .\\streamdock.ps1 serve в отдельном терминале", file=sys.stderr)
        return 1
    except CliError as exc:
        print(safe_text(str(exc)), file=sys.stderr)
        return 1
    except (OSError, UnicodeError):
        print("Не удалось прочитать файл списка адресов в UTF-8", file=sys.stderr)
        return 1
    except (AttributeError, KeyError, TypeError, ValueError):
        print("Не удалось прочитать состояние задачи из ответа StreamDock", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
