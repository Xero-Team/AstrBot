import asyncio
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from astrbot.core.auth.models import WEBCHAT_INSTANCE_TOOL_ACTIONS
from astrbot.core.message.components import UIInteraction, ViewContext
from astrbot.core.message.interactive_ui import (
    VIEW_ERROR_MESSAGES,
    ViewActionRequest,
    ViewError,
    view_store,
)
from astrbot.dashboard.async_utils import run_maybe_async
from astrbot.dashboard.responses import error, ok
from astrbot.dashboard.schemas import (
    ChatMessagePatchRequest,
    ChatMessageRegenerateRequest,
    ChatSessionBatchDeleteRequest,
    ChatSessionPatchRequest,
    ChatShareCreateRequest,
    ChatThreadCreateRequest,
    ChatThreadMessageRequest,
    model_patch_dict,
)
from astrbot.dashboard.services.chat_service import (
    ChatService,
    ChatServiceError,
)
from astrbot.dashboard.services.chat_view_session_service import (
    CHAT_VIEW_SESSION_COOKIE_NAME,
    ChatViewSessionService,
)

from .auth import AuthContext, require_scope, use_secure_dashboard_cookie
from .error_handling import service_error_response

router = APIRouter(tags=["Chat"])
_SSE_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Server-sent chat stream or an error envelope",
        "content": {"text/event-stream": {"schema": {"type": "string"}}},
    }
}


async def get_service(request: Request) -> ChatService:
    return request.app.state.services.chat


async def get_view_session_service(request: Request) -> ChatViewSessionService:
    return request.app.state.services.chat_view_sessions


async def require_chat_scope(request: Request) -> AuthContext:
    return await require_scope(request, "chat")


async def _json_or_none(request: Request) -> dict[str, Any] | None:
    try:
        data = await request.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def _run(operation):
    try:
        result = await run_maybe_async(operation)
        return ok(result)
    except ChatServiceError as exc:
        return service_error_response(exc)


def _file_response(file_path: str, mimetype: str | None):
    if mimetype:
        return FileResponse(file_path, media_type=mimetype)
    return FileResponse(file_path)


async def _send_chat(
    *,
    request: Request,
    username: str,
    auth: AuthContext,
    service: ChatService,
    payload: dict[str, Any] | None = None,
):
    post_data = payload if payload is not None else await _json_or_none(request)
    if post_data is None:
        return JSONResponse(error("Missing JSON body"))
    if payload is not None and post_data.get("_platform_history_id", "webchat") in {
        "webchat",
        "webchat_thread",
    }:
        # Regenerate/thread routes build a server-owned payload from the
        # request. Preserve only the in-memory proof map; action/resource and
        # principal facts are reconstructed below and never trusted here.
        original = await _json_or_none(request)
        raw_tokens = (
            original.get(
                "_webchat_step_up_tokens", original.get("webchat_step_up_tokens")
            )
            if original
            else None
        )
        if isinstance(raw_tokens, dict):
            post_data = dict(post_data)
            post_data["_webchat_step_up_tokens"] = raw_tokens

    try:
        dashboard_principal: dict[str, object] | None = None
        if auth.via == "jwt" and auth.account_id and auth.sid:
            dashboard_principal = {
                "account_id": auth.account_id,
                "sid": auth.sid,
                "username": auth.username,
                "auth_strength": auth.auth_strength,
            }
            raw_tokens = post_data.get(
                "_webchat_step_up_tokens",
                post_data.get("webchat_step_up_tokens"),
            )
            if isinstance(raw_tokens, dict):
                dashboard_principal["step_up_tokens"] = {
                    action: token
                    for action, token in raw_tokens.items()
                    if action in WEBCHAT_INSTANCE_TOOL_ACTIONS
                    and isinstance(token, str)
                    and 0 < len(token) <= 512
                }
        stream = await service.build_chat_stream(
            username,
            post_data,
            dashboard_principal=dashboard_principal,
        )
    except ChatServiceError as exc:
        return JSONResponse(service_error_response(exc))

    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Transfer-Encoding": "chunked",
            "Connection": "keep-alive",
        },
    )


@router.post("/chat/transcriptions")
async def transcribe_chat_audio(
    file: UploadFile = File(...),
    provider_id: str = Form(default=""),
    _auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    try:
        return await _run(lambda: service.transcribe_audio(file, provider_id))
    finally:
        await file.close()


@router.get("/chat/sessions/new")
async def create_chat_session(
    request: Request,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(
        lambda: service.new_session(
            auth.username,
            request.query_params.get("platform_id") or "webchat",
        )
    )


@router.post("/chat/sessions/batch-delete")
async def batch_delete_chat_sessions(
    payload: ChatSessionBatchDeleteRequest,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(
        lambda: service.batch_delete_sessions(auth.username, payload.session_ids)
    )


@router.get("/chat/sessions/{session_id}")
async def get_chat_session(
    session_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=1000, ge=1, le=1000),
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(
        lambda: service.get_session(
            auth.username,
            session_id,
            page=page,
            page_size=page_size,
        )
    )


@router.post("/chat/sessions/{session_id}/share")
async def create_chat_share(
    session_id: str,
    payload: ChatShareCreateRequest,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(
        lambda: service.create_share(
            auth.username,
            session_id,
            payload.expires_in_days,
        )
    )


@router.get("/chat/sessions/{session_id}/shares")
async def list_chat_shares(
    session_id: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(lambda: service.list_shares(auth.username, session_id))


@router.delete("/chat/shares/{share_id}")
async def revoke_chat_share(
    share_id: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(lambda: service.revoke_share(auth.username, share_id))


@router.get("/shares/{token}")
async def get_shared_conversation(
    token: str,
    service: ChatService = Depends(get_service),
):
    """Serve a shared transcript without Dashboard authentication."""
    try:
        return ok(await service.get_shared_transcript(token))
    except ChatServiceError:
        return JSONResponse(error("Share not found"), status_code=404)


def _view_error_response(
    exc: ViewError,
    *,
    snapshot: dict[str, Any] | None = None,
):
    payload: dict[str, Any] = {
        "code": exc.code,
        "message": VIEW_ERROR_MESSAGES.get(
            exc.code,
            "The view request could not be completed.",
        ),
    }
    if snapshot is not None:
        payload["snapshot"] = snapshot
    if exc.code in {
        "REVISION_CONFLICT",
        "ACTION_IN_PROGRESS",
        "ACTION_OUTCOME_UNKNOWN",
    }:
        status_code = 409
    elif exc.code in {"VIEW_UNAVAILABLE", "ACTION_NOT_FOUND"}:
        status_code = 404
    elif exc.code == "INVALID_INPUT":
        status_code = 422
    else:
        status_code = 403
    return JSONResponse(payload, status_code=status_code)


@router.get("/chat/views/{view_id}")
async def get_chat_view(
    view_id: str,
    request: Request,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
    sessions: ChatViewSessionService = Depends(get_view_session_service),
):
    """Return an authorized card snapshot and a sandboxed host session."""
    try:
        record, plugin, spec = await service.get_chat_view(auth.username, view_id)
        created = await sessions.create_session(
            username=auth.username,
            auth_session_id=auth.sid,
            view_id=view_id,
            module=record["module"],
            name=spec.name,
            version=spec.version,
        )
    except ViewError as exc:
        return _view_error_response(exc)
    response = JSONResponse(
        ok(
            {
                "id": view_id,
                "name": spec.name,
                "title": spec.title,
                "description": spec.description,
                "target": spec.target,
                "data": record["data"],
                "revision": record["revision"],
                "text": record["text"],
                "actions": spec.actions,
                "plugin": {
                    "name": plugin.name,
                    "display_name": plugin.display_name or plugin.name,
                },
                "session": created.data,
            }
        )
    )
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        CHAT_VIEW_SESSION_COOKIE_NAME,
        created.cookie_secret,
        max_age=created.cookie_max_age,
        httponly=True,
        samesite="strict",
        secure=use_secure_dashboard_cookie(request),
        path=created.cookie_path,
    )
    return response


@router.post("/chat/views/{view_id}/actions", responses=_SSE_RESPONSE)
async def run_chat_view_action(
    view_id: str,
    payload: ViewActionRequest,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    """Submit an authenticated view action to the message pipeline."""
    try:
        record, _, spec = await service.get_chat_view(auth.username, view_id)
        if payload.action_id not in spec.actions:
            raise ViewError(
                "ACTION_NOT_ALLOWED",
                "This action is not declared by the view.",
            )
        previous = await asyncio.to_thread(view_store.begin, view_id, payload)
        if previous is not None:
            return JSONResponse(previous)
        record = await asyncio.to_thread(view_store.get, view_id)
        interaction = UIInteraction(
            action_id=payload.action_id,
            interaction_id=payload.interaction_id,
            data=payload.data,
            source_message_id=record["message_id"],
            view=ViewContext(
                **{
                    key: record[key]
                    for key in ("id", "name", "version", "revision", "data")
                }
            ),
        )
        post_data: dict[str, Any] = {
            "session_id": record["session_id"],
            "message": [{"type": "plain", "text": payload.action_id}],
            "_skip_user_history": True,
            "_platform_history_id": record["history_platform_id"],
        }
        if record["history_platform_id"] == "webchat_thread":
            thread = await service.db.get_webchat_thread_by_id(record["session_id"])
            if thread is not None:
                post_data["_thread_selected_text"] = thread.selected_text
        api_key_principal: dict[str, object] | None = None
        dashboard_principal: dict[str, object] | None = None
        if auth.via == "api_key":
            api_key_principal = {
                "key_id": auth.api_key_id,
                "scopes": auth.scopes,
            }
        elif auth.account_id and auth.sid:
            dashboard_principal = {
                "account_id": auth.account_id,
                "sid": auth.sid,
                "username": auth.username,
                "auth_strength": auth.auth_strength,
            }
        try:
            stream = await service.build_chat_stream(
                auth.username,
                post_data,
                api_key_principal=api_key_principal,
                dashboard_principal=dashboard_principal,
                ui_interaction=interaction,
                ui_plugin_module=record["module"],
            )
        except asyncio.CancelledError, Exception:
            await asyncio.to_thread(
                view_store.finish,
                view_id,
                payload.interaction_id,
                error={
                    "code": "ACTION_FAILED",
                    "message": "The action could not be dispatched.",
                },
            )
            raise
        return StreamingResponse(
            stream,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Transfer-Encoding": "chunked",
                "Connection": "keep-alive",
            },
        )
    except ViewError as exc:
        snapshot = None
        if exc.code == "REVISION_CONFLICT":
            try:
                current = await asyncio.to_thread(view_store.get, view_id)
                snapshot = {
                    "data": current["data"],
                    "revision": current["revision"],
                }
            except ViewError:
                snapshot = None
        return _view_error_response(exc, snapshot=snapshot)


@router.get("/chat/views/{view_id}/actions/{interaction_id}")
async def get_chat_view_action(
    view_id: str,
    interaction_id: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    """Read an accepted view action without executing plugin code again."""
    try:
        await service.get_chat_view(auth.username, view_id)
        return JSONResponse(
            await asyncio.to_thread(
                view_store.action_outcome,
                view_id,
                interaction_id,
            )
        )
    except ViewError as exc:
        return _view_error_response(exc)


@router.get("/chat/features")
async def get_chat_features(
    request: Request,
    _auth: AuthContext = Depends(require_chat_scope),
):
    """Return ChatUI feature flags derived from the runtime configuration."""
    config = getattr(request.app.state, "astrbot_config", None)
    config_getter = getattr(config, "get", None)
    dashboard = config_getter("dashboard", {}) if callable(config_getter) else {}
    multi = (
        dashboard.get("chatui_multi_model", {}) if isinstance(dashboard, dict) else {}
    )
    enable = bool(multi.get("enable", False)) if isinstance(multi, dict) else False
    try:
        max_models = int(multi.get("max_models", 3))
    except TypeError, ValueError:
        max_models = 3
    max_models = max(2, min(8, max_models))
    return ok({"multi_model": {"enable": enable, "max_models": max_models}})


@router.patch("/chat/sessions/{session_id}")
async def update_chat_session(
    session_id: str,
    payload: ChatSessionPatchRequest,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(
        lambda: service.update_session_display_name(
            auth.username,
            session_id,
            payload.display_name,
        )
    )


@router.delete("/chat/sessions/{session_id}")
async def delete_chat_session(
    session_id: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(lambda: service.delete_webchat_session(auth.username, session_id))


@router.post("/chat/sessions/{session_id}/stop")
async def stop_chat_session(
    session_id: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(lambda: service.stop_session(auth.username, session_id))


@router.get("/chat/runs/{run_id}/stream", responses=_SSE_RESPONSE)
async def resume_chat_run(
    run_id: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    try:
        stream = await service.build_chat_run_stream(auth.username, run_id)
    except ChatServiceError:
        return JSONResponse(error("Chat run is unavailable"))

    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Transfer-Encoding": "chunked",
            "Connection": "keep-alive",
        },
    )


@router.patch("/chat/sessions/{session_id}/messages/{message_id}")
async def update_chat_message(
    session_id: str,
    message_id: str,
    payload: ChatMessagePatchRequest,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(
        lambda: service.update_message(
            auth.username,
            {
                "session_id": session_id,
                "message_id": message_id,
                **model_patch_dict(payload),
            },
        )
    )


@router.post(
    "/chat/sessions/{session_id}/messages/{message_id}/regenerate",
    responses=_SSE_RESPONSE,
)
async def regenerate_chat_message(
    session_id: str,
    message_id: str,
    request: Request,
    payload: ChatMessageRegenerateRequest | None = None,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    body = model_patch_dict(payload) if payload is not None else {}
    try:
        chat_payload = await service.prepare_regenerate_message_payload(
            auth.username,
            {"session_id": session_id, "message_id": message_id, **body},
        )
    except ChatServiceError as exc:
        return JSONResponse(service_error_response(exc))
    return await _send_chat(
        request=request,
        username=auth.username,
        auth=auth,
        service=service,
        payload=chat_payload,
    )


@router.get("/chat/configs")
async def chat_configs(
    request: Request,
    _auth: AuthContext = Depends(require_chat_scope),
):
    return ok(request.app.state.services.config_profiles.list_profiles())


@router.post("/chat/threads")
async def create_chat_thread(
    payload: ChatThreadCreateRequest,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(
        lambda: service.create_thread(auth.username, model_patch_dict(payload))
    )


@router.get("/chat/threads/{thread_id}")
async def get_chat_thread(
    thread_id: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(lambda: service.get_thread(auth.username, thread_id))


@router.delete("/chat/threads/{thread_id}")
async def delete_chat_thread(
    thread_id: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    return await _run(lambda: service.delete_thread(auth.username, thread_id))


@router.post("/chat/threads/{thread_id}/messages", responses=_SSE_RESPONSE)
async def send_chat_thread_message(
    thread_id: str,
    request: Request,
    payload: ChatThreadMessageRequest,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatService = Depends(get_service),
):
    try:
        chat_payload = await service.prepare_thread_chat_payload(
            auth.username,
            {"thread_id": thread_id, **model_patch_dict(payload)},
        )
    except ChatServiceError as exc:
        return JSONResponse(service_error_response(exc))
    return await _send_chat(
        request=request,
        username=auth.username,
        auth=auth,
        service=service,
        payload=chat_payload,
    )
