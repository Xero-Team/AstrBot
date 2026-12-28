import mimetypes
from pathlib import Path
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

from astrbot.core.auth.models import Resource
from astrbot.core.utils.media_utils import MEDIA_MIME_EXTENSIONS
from astrbot.dashboard.async_utils import run_maybe_async
from astrbot.dashboard.responses import error, ok
from astrbot.dashboard.schemas import ChatUploadInitRequest, ChatUploadSessionRequest
from astrbot.dashboard.services.chat_service import ChatService, ChatServiceError
from astrbot.dashboard.services.file_service import FileService, FileServiceError
from astrbot.dashboard.services.plugin_file_ticket_service import (
    content_disposition_header,
)
from astrbot.dashboard.upload_utils import UploadFileAdapter

from .auth import AuthContext, object_resource, require_resource_action, require_scope

router = APIRouter(tags=["Files"])
_BINARY_FILE_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "File bytes or an error envelope",
        "content": {
            "application/octet-stream": {
                "schema": {"type": "string", "format": "binary"}
            }
        },
    }
}


async def get_service(request: Request) -> FileService:
    return request.app.state.services.files


async def get_chat_service(request: Request) -> ChatService:
    return request.app.state.services.chat


async def require_file_scope(request: Request) -> AuthContext:
    auth = await require_scope(request, "file")
    attachment_id = request.path_params.get("attachment_id")
    resource = (
        object_resource("file", attachment_id)
        if attachment_id
        else Resource.named("file", "collection")
    )
    await require_resource_action(
        request,
        auth,
        action="data.manage",
        resource=resource,
    )
    return auth


async def _serve_token_file(file_token: str, service: FileService):
    try:
        file_path, owned = await service.claim_token_file(file_token)
        background = (
            BackgroundTask(service.file_token_service.release_token, file_token)
            if owned
            else None
        )
        return attachment_file_response(
            file_path,
            mimetypes.guess_type(file_path)[0],
            background=background,
        )
    except FileServiceError as exc:
        raise HTTPException(status_code=404) from exc


# Media types the ChatUI renders inline. The set is derived from the shared
# media registry so platform attachments (.wav, .mov, .avif, ...) keep the
# Content-Type their <audio>/<video>/<img> element needs; anything else,
# including svg/html/script payloads, falls back to application/octet-stream.
_SAFE_MEDIA_TYPES = frozenset(MEDIA_MIME_EXTENSIONS) | {
    "image/vnd.microsoft.icon",
    "image/x-icon",
    "text/plain",
}


def _attachment_media_type(mimetype: str | None) -> str:
    candidate = (mimetype or "").split(";", 1)[0].strip().lower()
    return candidate if candidate in _SAFE_MEDIA_TYPES else "application/octet-stream"


def attachment_file_response(
    file_path: str,
    mimetype: str | None = None,
    *,
    background: BackgroundTask | None = None,
) -> FileResponse:
    return FileResponse(
        file_path,
        media_type=_attachment_media_type(mimetype),
        headers={
            "Content-Disposition": content_disposition_header(
                "attachment",
                Path(file_path).name,
            ),
            "X-Content-Type-Options": "nosniff",
        },
        background=background,
    )


async def _run_file(operation, *, error_message: str = "File access error"):
    try:
        result = await run_maybe_async(operation)
        return result
    except ChatServiceError as exc:
        return error(str(exc))
    except FileNotFoundError, OSError:
        return error(error_message)


async def _run_chat_upload(operation):
    result = await _run_file(operation)
    if isinstance(result, dict) and result.get("status") == "error":
        return result
    return ok(result)


async def _upload_file(file: UploadFile, service: ChatService):
    return await _run_chat_upload(
        lambda: service.save_uploaded_file(UploadFileAdapter(file))
    )


@router.get("/files/tokens/{file_token}", responses=_BINARY_FILE_RESPONSE)
async def get_token_file(
    file_token: str,
    service: FileService = Depends(get_service),
):
    return await _serve_token_file(file_token, service)


@router.post("/files")
async def upload_file(
    file: UploadFile = File(...),
    _auth: AuthContext = Depends(require_file_scope),
    service: ChatService = Depends(get_chat_service),
):
    return await _upload_file(file, service)


@router.post("/files/upload/init")
async def init_file_upload(
    payload: ChatUploadInitRequest,
    auth: AuthContext = Depends(require_file_scope),
    service: ChatService = Depends(get_chat_service),
):
    return await _run_chat_upload(
        lambda: service.upload_init(
            payload.model_dump(exclude_none=True), owner=auth.username
        )
    )


@router.post("/files/upload/chunk")
async def upload_file_chunk(
    upload_id: str = Form(...),
    chunk_index: str = Form(...),
    chunk: UploadFile = File(...),
    auth: AuthContext = Depends(require_file_scope),
    service: ChatService = Depends(get_chat_service),
):
    return await _run_chat_upload(
        lambda: service.upload_chunk(
            upload_id=upload_id,
            chunk_index_str=chunk_index,
            chunk_file=UploadFileAdapter(chunk),
            owner=auth.username,
        )
    )


@router.post("/files/upload/complete")
async def complete_file_upload(
    payload: ChatUploadSessionRequest,
    auth: AuthContext = Depends(require_file_scope),
    service: ChatService = Depends(get_chat_service),
):
    return await _run_chat_upload(
        lambda: service.upload_complete(
            payload.model_dump(exclude_none=True), owner=auth.username
        )
    )


@router.post("/files/upload/abort")
async def abort_file_upload(
    payload: ChatUploadSessionRequest,
    auth: AuthContext = Depends(require_file_scope),
    service: ChatService = Depends(get_chat_service),
):
    return await _run_chat_upload(
        lambda: service.upload_abort(
            payload.model_dump(exclude_none=True), owner=auth.username
        )
    )


@router.post("/files/upload/status")
async def status_file_upload(
    payload: ChatUploadSessionRequest,
    auth: AuthContext = Depends(require_file_scope),
    service: ChatService = Depends(get_chat_service),
):
    return await _run_chat_upload(
        lambda: service.upload_status(
            payload.model_dump(exclude_none=True), owner=auth.username
        )
    )


@router.get("/files/content", responses=_BINARY_FILE_RESPONSE)
async def get_file_by_name(
    filename: str | None = Query(default=None),
    _auth: AuthContext = Depends(require_file_scope),
    service: ChatService = Depends(get_chat_service),
):
    result = await _run_file(lambda: service.resolve_webchat_file(filename))
    if isinstance(result, dict) and result.get("status") == "error":
        return result
    file_path, mimetype = result
    return attachment_file_response(file_path, mimetype)


@router.get("/files/{attachment_id}", responses=_BINARY_FILE_RESPONSE)
@router.get("/files/{attachment_id}/content", responses=_BINARY_FILE_RESPONSE)
async def get_file(
    attachment_id: str,
    _auth: AuthContext = Depends(require_file_scope),
    service: ChatService = Depends(get_chat_service),
):
    result = await _run_file(lambda: service.resolve_attachment_file(attachment_id))
    if isinstance(result, dict) and result.get("status") == "error":
        return result
    file_path, mimetype = result
    return attachment_file_response(file_path, mimetype)


@router.delete("/files/{attachment_id}")
async def delete_file(
    attachment_id: str,
    _auth: AuthContext = Depends(require_file_scope),
    service: ChatService = Depends(get_chat_service),
):
    try:
        deleted = await service.delete_attachment(attachment_id)
    except ChatServiceError:
        return JSONResponse(error("File access error"), status_code=500)
    if not deleted:
        return JSONResponse(error("Attachment not found"), status_code=404)
    return ok({"attachment_id": attachment_id})
