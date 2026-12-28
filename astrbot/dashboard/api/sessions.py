from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from astrbot import logger
from astrbot.core.auth.models import AuthorizationValueError, Resource
from astrbot.dashboard.async_utils import run_maybe_async
from astrbot.dashboard.responses import ApiError, ok
from astrbot.dashboard.schemas import (
    BatchSessionProviderRequest,
    BatchSessionServiceRequest,
    SessionGroupRequest,
    SessionRuleRequest,
    UmoListRequest,
)
from astrbot.dashboard.services.session_management_service import (
    SessionManagementService,
    SessionManagementServiceError,
)

from .auth import AuthContext, require_resource_action, require_scope
from .error_handling import internal_error_response, service_error_response

router = APIRouter(tags=["Sessions"])


async def get_service(request: Request) -> SessionManagementService:
    return request.app.state.services.sessions


async def require_data_scope(request: Request) -> AuthContext:
    return await require_scope(request, "data")


async def _payload_umos(
    service: SessionManagementService,
    payload: dict,
) -> list[str]:
    """Resolve every UMO target a mutation can reach before authorizing it."""

    return await service.resolve_mutation_umos(payload)


async def _authorize_session_umos(
    request: Request,
    auth: AuthContext,
    service: SessionManagementService,
    umos: list[str],
    *,
    action: str = "data.manage",
) -> None:
    """Authorize every server-resolved session target for one mutation."""

    for umo in sorted(set(umos)):
        try:
            resource = Resource.session(service.resolve_umo_config_id(umo), umo)
        except (AuthorizationValueError, SessionManagementServiceError) as exc:
            raise ApiError("Invalid session target", status_code=400) from exc
        await require_resource_action(request, auth, action=action, resource=resource)


async def _group_umos_for_mutation(
    service: SessionManagementService,
    payload: dict,
    *,
    group_id: str | None = None,
) -> list[str]:
    """Return every session a group operation can read or change."""

    targets: set[str] = set()
    for key in ("umos", "add_umos", "remove_umos"):
        values = payload.get(key)
        if values:
            targets.update(service._validate_umo_list(values))
    if group_id:
        groups = await service.get_groups()
        group = groups.get(group_id)
        if group is None:
            raise SessionManagementServiceError(f"分组 '{group_id}' 不存在")
        targets.update(service._normalize_group_umos(group.get("umos", [])))
    return sorted(targets)


def _service_error(exc: SessionManagementServiceError) -> dict:
    return service_error_response(exc)


def _unexpected_error(prefix: str, exc: Exception):
    return internal_error_response(logger, prefix, exc)


async def _run(operation, *, label: str) -> dict | JSONResponse:
    try:
        result = await run_maybe_async(operation)
        return ok(result)
    except SessionManagementServiceError as exc:
        return _service_error(exc)
    except Exception as exc:
        return _unexpected_error(label, exc)


@router.get("/sessions")
async def list_sessions(
    page: int = Query(1),
    page_size: int = Query(20),
    search: str = Query(""),
    message_type: str = Query("all"),
    platform: str = Query(""),
    _auth: AuthContext = Depends(require_data_scope),
    service: SessionManagementService = Depends(get_service),
):
    try:
        return ok(
            await service.list_all_umos_with_status(
                page=page,
                page_size=page_size,
                search=search.strip(),
                message_type=message_type,
                platform=platform,
            )
        )
    except SessionManagementServiceError as exc:
        return _service_error(exc)
    except Exception as exc:
        return _unexpected_error("获取会话状态列表失败", exc)


@router.get("/sessions/active-umos")
async def list_active_umos(
    platform_id: str = Query(""),
    _auth: AuthContext = Depends(require_data_scope),
    service: SessionManagementService = Depends(get_service),
):
    try:
        return ok(await service.list_active_umos(platform_id=platform_id))
    except SessionManagementServiceError as exc:
        return _service_error(exc)
    except Exception as exc:
        return _unexpected_error("获取 UMO 列表失败", exc)


@router.get("/sessions/senders")
async def list_session_senders(
    search: str = Query("", max_length=512),
    limit: int = Query(50, ge=1, le=100),
    page: int = Query(1, ge=1),
    sender_ids: list[str] | None = Query(None, max_length=100),
    _auth: AuthContext = Depends(require_data_scope),
    service: SessionManagementService = Depends(get_service),
):
    """Search known senders for ID selection.

    Args:
        search: Substring matched against sender and session metadata.
        limit: Maximum number of suggestions per page.
        page: One-based page of deduplicated suggestions.
        sender_ids: Resolve the latest record for each exact sender ID.
        _auth: Authenticated caller with the data scope.
        service: Session management service.

    Returns:
        Response envelope containing sender suggestions.
    """
    return await _run(
        lambda: service.list_senders(search, limit, sender_ids, page),
        label="Failed to list session senders",
    )


@router.get("/sessions/rules")
async def list_session_rules(
    page: int = Query(1),
    page_size: int = Query(10),
    search: str = Query(""),
    target_type: str = Query("session"),
    _auth: AuthContext = Depends(require_data_scope),
    service: SessionManagementService = Depends(get_service),
):
    try:
        return ok(
            await service.list_session_rules(
                page=page,
                page_size=page_size,
                search=search.strip(),
                target_type=target_type,
            )
        )
    except SessionManagementServiceError as exc:
        return _service_error(exc)
    except Exception as exc:
        return _unexpected_error("获取规则列表失败", exc)


@router.post("/sessions/rules")
async def update_session_rule(
    payload: SessionRuleRequest,
    request: Request,
    auth: AuthContext = Depends(require_data_scope),
    service: SessionManagementService = Depends(get_service),
):
    try:
        body = payload.model_dump(exclude_none=True)
        if body.get("target_type") != "sender":
            await _authorize_session_umos(
                request, auth, service, await _payload_umos(service, body)
            )
        return ok(await service.update_session_rule(body))
    except ApiError:
        raise
    except SessionManagementServiceError as exc:
        return _service_error(exc)
    except Exception as exc:
        return _unexpected_error("更新会话规则失败", exc)


@router.post("/sessions/rules/delete")
async def delete_session_rule(
    payload: UmoListRequest,
    request: Request,
    auth: AuthContext = Depends(require_data_scope),
    service: SessionManagementService = Depends(get_service),
):
    try:
        body = payload.model_dump(exclude_none=True)
        if body.get("target_type") != "sender":
            await _authorize_session_umos(
                request, auth, service, await _payload_umos(service, body)
            )
        return ok(await service.delete_session_rules(body))
    except ApiError:
        raise
    except SessionManagementServiceError as exc:
        return _service_error(exc)
    except Exception as exc:
        return _unexpected_error("删除会话规则失败", exc)


@router.patch("/sessions/provider")
async def update_session_provider(
    payload: BatchSessionProviderRequest,
    request: Request,
    auth: AuthContext = Depends(require_data_scope),
    service: SessionManagementService = Depends(get_service),
):
    try:
        body = payload.model_dump(exclude_none=True)
        await _authorize_session_umos(
            request, auth, service, await _payload_umos(service, body)
        )
        return ok(await service.batch_update_provider(body))
    except ApiError:
        raise
    except SessionManagementServiceError as exc:
        return _service_error(exc)
    except Exception as exc:
        return _unexpected_error("批量更新 Provider 失败", exc)


@router.patch("/sessions/service")
async def update_session_service(
    payload: BatchSessionServiceRequest,
    request: Request,
    auth: AuthContext = Depends(require_data_scope),
    service: SessionManagementService = Depends(get_service),
):
    try:
        body = payload.model_dump(exclude_none=True)
        await _authorize_session_umos(
            request, auth, service, await _payload_umos(service, body)
        )
        return ok(await service.batch_update_service(body))
    except ApiError:
        raise
    except SessionManagementServiceError as exc:
        return _service_error(exc)
    except Exception as exc:
        return _unexpected_error("批量更新服务状态失败", exc)


@router.get("/session-groups")
async def list_session_groups(
    _auth: AuthContext = Depends(require_data_scope),
    service: SessionManagementService = Depends(get_service),
):
    try:
        return ok(await service.list_groups())
    except SessionManagementServiceError as exc:
        return _service_error(exc)
    except Exception as exc:
        return _unexpected_error("获取分组列表失败", exc)


@router.post("/session-groups")
async def create_session_group(
    payload: SessionGroupRequest,
    request: Request,
    auth: AuthContext = Depends(require_data_scope),
    service: SessionManagementService = Depends(get_service),
):
    try:
        body = payload.model_dump(exclude_none=True)
        await _authorize_session_umos(
            request,
            auth,
            service,
            await _group_umos_for_mutation(service, body),
        )
        return ok(await service.create_group(body))
    except ApiError:
        raise
    except SessionManagementServiceError as exc:
        return _service_error(exc)
    except Exception as exc:
        return _unexpected_error("创建分组失败", exc)


@router.put("/session-groups/{group_id}")
async def update_session_group(
    group_id: str,
    payload: SessionGroupRequest,
    request: Request,
    auth: AuthContext = Depends(require_data_scope),
    service: SessionManagementService = Depends(get_service),
):
    try:
        body = payload.model_dump(exclude_none=True)
        declared_ids = {
            value
            for key in ("id", "group_id")
            if (value := body.pop(key, None)) is not None
        }
        if any(value != group_id for value in declared_ids):
            raise ApiError("分组 ID 与路径不一致", status_code=400)
        await _authorize_session_umos(
            request,
            auth,
            service,
            await _group_umos_for_mutation(service, body, group_id=group_id),
        )
        return ok(await service.update_group({"group_id": group_id, **body}))
    except ApiError:
        raise
    except SessionManagementServiceError as exc:
        return _service_error(exc)
    except Exception as exc:
        return _unexpected_error("更新分组失败", exc)


@router.delete("/session-groups/{group_id}")
async def delete_session_group(
    group_id: str,
    request: Request,
    auth: AuthContext = Depends(require_data_scope),
    service: SessionManagementService = Depends(get_service),
):
    try:
        await _authorize_session_umos(
            request,
            auth,
            service,
            await _group_umos_for_mutation(service, {}, group_id=group_id),
        )
        return ok(await service.delete_group({"group_id": group_id}))
    except ApiError:
        raise
    except SessionManagementServiceError as exc:
        return _service_error(exc)
    except Exception as exc:
        return _unexpected_error("删除分组失败", exc)
