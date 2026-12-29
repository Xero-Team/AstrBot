"""BTW work-session visibility routes."""

from fastapi import APIRouter, Depends, Request

from astrbot.core.agent.loop_policy import is_btw_enabled
from astrbot.dashboard.responses import ApiError, ok
from astrbot.dashboard.services.btw_service import BtwService

from .auth import AuthContext, require_scope

router = APIRouter(tags=["BTW"])


async def require_btw_scope(request: Request) -> AuthContext:
    """Require a Dashboard session with chat scope for internal run data.

    Work sessions span profiles and message origins, so a developer API key
    cannot be scoped to the rows they contain.  Keep this surface on the same
    authenticated control plane as the Dashboard page instead of widening the
    ``chat`` API-key capability to every retained task.
    """
    auth = await require_scope(request, "chat")
    if auth.via == "api_key":
        raise ApiError("Dashboard session required", status_code=403)
    return auth


async def get_service(request: Request) -> BtwService:
    return request.app.state.services.btw


def _profile_btw_enabled(request: Request, config_id: str | None) -> bool:
    """Return whether the requested profile, or any profile, enables BTW."""
    services = getattr(request.app.state, "services", None)
    profiles = getattr(services, "config_profiles", None)
    acm = getattr(profiles, "acm", None)
    configs = getattr(acm, "confs", None)
    if not isinstance(configs, dict):
        return False
    if config_id:
        return is_btw_enabled(configs.get(config_id))
    return any(is_btw_enabled(config) for config in configs.values())


@router.get("/btw/work-sessions")
async def list_work_sessions(
    request: Request,
    config_id: str | None = None,
    summary: bool = False,
    session_id: str | None = None,
    _auth: AuthContext = Depends(require_btw_scope),
    service: BtwService = Depends(get_service),
):
    """List active and retained BTW work sessions with delegation progress."""
    config_id = config_id or request.headers.get("X-AstrBot-Config-Id")
    config_id = config_id.strip() if config_id else None
    if not _profile_btw_enabled(request, config_id):
        return ok({"sessions": []})
    return ok(
        {
            "sessions": await service.list_work_sessions(
                config_id=config_id,
                session_id=session_id,
                summary=summary,
            )
        }
    )
