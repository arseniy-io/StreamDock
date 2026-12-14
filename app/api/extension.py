from urllib.parse import urlparse

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Path, Query, Request
from starlette.concurrency import run_in_threadpool

from app.api.tasks import _task_response
from app.models.schemas import (
    BrowserDownloadRequest, DownloadQueueClearResponse, DownloadQueueResponse, ExtensionRequestResponse,
    ExtensionStreamDownloadRequest, ObservedQueueEntry, TaskCreatedResponse,
)
from app.services.browser_download import MAX_BROWSER_CHUNK
from app.services.extension_downloader import MediaDnsError, sanitize_extension_headers, validate_media_url, validate_public_media_url
from app.services.extension_requests import REQUEST_ID, AppStopping
from app.services.instagram import canonical_instagram_url, is_instagram_media_url
from app.services.instagram_details import empty_details, merge_browser_details
from app.services.task_manager import task_manager
from app.services.youtube import canonical_youtube_url, youtube_session_cookies


router = APIRouter(prefix="/api/extension", tags=["extension"])


@router.post("/download", response_model=TaskCreatedResponse, response_model_exclude_none=True, status_code=202)
def create_extension_download(
    payload: ExtensionStreamDownloadRequest,
    extension_marker: str | None = Header(default=None, alias="X-StreamDock-Extension"),
    legacy_extension_marker: str | None = Header(default=None, alias="X-Save-Video-Extension"),
    youtube_session: str | None = Header(default=None, alias="X-StreamDock-YouTube-Session"),
) -> TaskCreatedResponse:
    # Пользовательская веб-страница не может отправить этот JSON-запрос из-за CORS,
    # а маркер дополнительно отделяет локальное расширение от обычного frontend.
    if extension_marker != "1" and legacy_extension_marker != "1":
        raise HTTPException(status_code=403, detail="Запрос доступен только локальному расширению")

    if payload.stream_kind == "audio":
        raise HTTPException(status_code=422, detail="В расширении доступна загрузка видео со звуком")

    if urlparse(str(payload.stream_url)).hostname == "web.telegram.org":
        raise HTTPException(status_code=422, detail="Видео Telegram нужно скачивать через открытую вкладку. Обновите расширение StreamDock и выберите видео заново")

    try:
        page_url = str(payload.page_url) if payload.page_url else None
        instagram_url = canonical_instagram_url(page_url) or canonical_instagram_url(str(payload.stream_url))
        youtube_url = canonical_youtube_url(str(payload.stream_url))
        if instagram_url:
            # DNS может отличаться от браузерного и зависать при VPN. Проверка
            # сети принадлежит worker, где доступны proxy, повторы и запасной CDN.
            page_url = stream_url = validate_media_url(instagram_url)
        elif youtube_url:
            # Постоянная ссылка проверена по домену и ID; DNS проверит worker
            # с учётом уже настроенного proxy, как при обычной загрузке YouTube.
            page_url = stream_url = validate_media_url(youtube_url)
        else:
            page_url = validate_public_media_url(page_url) if page_url else None
            stream_url = validate_public_media_url(str(payload.stream_url))
        if youtube_url and not instagram_url:
            cookies = youtube_session_cookies(youtube_session) if extension_marker == "1" else {}
            headers = {"Cookie": "; ".join(f"{name}={value}" for name, value in cookies.items())} if cookies else {}
        else:
            headers = sanitize_extension_headers(payload.request_headers, page_url)
        if payload.include_transcription and not instagram_url:
            raise ValueError("Скачивание с транскрибацией доступно здесь только для роликов Instagram")
        media_url = None
        if payload.instagram_media_url:
            if not instagram_url or not is_instagram_media_url(str(payload.instagram_media_url)):
                raise ValueError("Некорректный адрес видео Instagram. Обновите страницу ролика")
            media_url = validate_media_url(str(payload.instagram_media_url))
        if payload.instagram_details is not None:
            if not instagram_url:
                raise ValueError("Сведения доступны здесь только для Instagram")
            merge_browser_details(empty_details(instagram_url), payload.instagram_details)
    except MediaDnsError as exc:
        try:
            existing = task_manager.get_extension_request_task(
                payload.client_request_id, stream_url=str(payload.stream_url),
            )
        except ValueError as conflict:
            raise HTTPException(status_code=409, detail=str(conflict)) from conflict
        if existing is not None:
            return TaskCreatedResponse(task_id=existing.task_id)
        raise HTTPException(status_code=503, detail={"code": "media_dns_unavailable", "message": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        task = task_manager.create_extension_download(
            stream_url,
            title=payload.title,
            stream_kind=payload.stream_kind,
            request_headers=headers,
            client_request_id=payload.client_request_id,
            include_transcription=payload.include_transcription,
            instagram_media_url=media_url,
            include_details=payload.include_details,
            browser_details=payload.instagram_details if payload.include_details else None,
        )
    except AppStopping as exc:
        raise stopping_response() from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return TaskCreatedResponse(task_id=task.task_id, bundle_id=task.bundle_id,
                               folder_name=task.output_folder.name if task.output_folder else None)


def require_extension(extension_marker: str | None = Header(default=None, alias="X-StreamDock-Extension")) -> None:
    if extension_marker != "1":
        raise HTTPException(status_code=403, detail="Запрос доступен только локальному расширению")


def stopping_response() -> HTTPException:
    return HTTPException(status_code=503, detail={"code": "app_stopping", "message": "StreamDock останавливается"})


def download_queue_response(removed: list[str] | None = None) -> dict:
    return {"jobs": [{
        **item.entry.model_dump(), "updated_at": item.updated_at, "can_clear": item.can_clear,
        "task": _task_response(item.task),
    } for item in task_manager.download_queue()], "removed": removed or []}


@router.get("/queue", response_model=DownloadQueueResponse, dependencies=[Depends(require_extension)])
def read_download_queue() -> dict:
    return download_queue_response()


@router.post("/queue/sync", response_model=DownloadQueueResponse, dependencies=[Depends(require_extension)])
def sync_download_queue(entries: list[ObservedQueueEntry] = Body(max_length=250)) -> dict:
    return download_queue_response(task_manager.observe_download_queue(entries))


@router.post("/queue/clear", response_model=DownloadQueueClearResponse, dependencies=[Depends(require_extension)])
def clear_download_queue(job_id: str | None = Query(default=None, pattern=REQUEST_ID)) -> dict:
    return task_manager.clear_download_queue(job_id)


@router.get("/requests/{client_request_id}", response_model=ExtensionRequestResponse,
            dependencies=[Depends(require_extension)])
def read_extension_request(client_request_id: str = Path(pattern=REQUEST_ID)) -> dict:
    try:
        return task_manager.extension_request_state(client_request_id)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="Не удалось проверить сохранённую задачу") from exc


@router.post("/requests/{client_request_id}/cancel", response_model=ExtensionRequestResponse,
             dependencies=[Depends(require_extension)])
def cancel_extension_request(client_request_id: str = Path(pattern=REQUEST_ID), only_unaccepted: bool = False) -> dict:
    try:
        return task_manager.extension_request_state(client_request_id, cancel=True, only_unaccepted=only_unaccepted)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="Не удалось подтвердить отмену задачи") from exc


@router.post("/download/{task_id}/resume", response_model=TaskCreatedResponse, status_code=202,
             dependencies=[Depends(require_extension)])
def resume_extension_download(task_id: str) -> TaskCreatedResponse:
    try:
        task = task_manager.resume_extension_download(task_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="После перезапуска откройте страницу с видео и выберите тот же поток. Скачанные части сохранены") from exc
    except AppStopping as exc:
        raise stopping_response() from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return TaskCreatedResponse(task_id=task.task_id)


@router.post("/download/{task_id}/transcribe", response_model=TaskCreatedResponse, status_code=202,
             dependencies=[Depends(require_extension)])
def transcribe_download(task_id: str = Path(pattern=REQUEST_ID)) -> TaskCreatedResponse:
    try:
        task = task_manager.transcribe_download(task_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Загрузка не найдена в StreamDock") from exc
    except AppStopping as exc:
        raise stopping_response() from exc
    except OSError as exc:
        raise HTTPException(status_code=409, detail="Не удалось открыть сохранённое видео") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return TaskCreatedResponse(task_id=task.task_id)


@router.post("/browser-download", response_model=TaskCreatedResponse, response_model_exclude_none=True, status_code=202,
             dependencies=[Depends(require_extension)])
def create_browser_download(payload: BrowserDownloadRequest) -> TaskCreatedResponse:
    try:
        task = task_manager.create_browser_download(payload.filename, payload.total_bytes,
                                                    payload.mime_type, payload.client_request_id)
    except AppStopping as exc:
        raise stopping_response() from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return TaskCreatedResponse(task_id=task.task_id)


@router.put("/browser-download/{task_id}", dependencies=[Depends(require_extension)])
async def append_browser_chunk(task_id: str, request: Request, offset: int = Query(ge=0)) -> dict[str, int]:
    receiver = task_manager.browser_download(task_id)
    task = task_manager.get(task_id)
    if receiver is None or task is None:
        raise HTTPException(status_code=404, detail="Загрузка больше не доступна")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BROWSER_CHUNK:
            raise HTTPException(status_code=413, detail="Часть видео слишком большая")
        data.extend(chunk)
    try:
        next_offset = await run_in_threadpool(receiver.append, offset, bytes(data), task.cancel_event)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=507, detail="Не удалось записать часть видео. Проверьте место на диске") from exc
    return {"offset": next_offset}


@router.get("/browser-download/{task_id}", dependencies=[Depends(require_extension)])
def browser_download_status(task_id: str) -> dict:
    task = task_manager.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Загрузка больше не доступна")
    receiver = task_manager.browser_download(task_id)
    return {"offset": receiver.offset if receiver else task.downloaded_bytes or 0,
            "status": task.status, "stage": task.stage}


@router.post("/browser-download/{task_id}/fail", dependencies=[Depends(require_extension)])
def fail_browser_download(task_id: str) -> dict[str, bool]:
    receiver = task_manager.browser_download(task_id)
    if receiver is not None:
        receiver.fail()
    return {"ok": True}
