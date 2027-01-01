"""Plugin view declarations and durable interactive message state."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
import uuid
from collections.abc import Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from astrbot.core.message.components import InteractiveView
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.dashboard_extension import build_bundle_assets
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

if TYPE_CHECKING:
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.star.star import PluginRegistry, StarMetadata

VIEW_ID_RE = r"^[a-z][a-z0-9-]{0,47}$"
ACTION_ID_RE = r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$"
_ACTION_TIMEOUT_SECONDS = 180
VIEW_ERROR_MESSAGES = {
    "FORBIDDEN": "This view is not accessible.",
    "VIEW_UNAVAILABLE": "This view is unavailable.",
    "ACTION_NOT_ALLOWED": "This action is not declared by the view.",
    "INVALID_INPUT": "The input was rejected.",
    "REVISION_CONFLICT": "The view has changed. Review it and try again.",
    "ACTION_IN_PROGRESS": "This action has already been accepted.",
    "ACTION_OUTCOME_UNKNOWN": "The action outcome is unknown.",
    "ACTION_NOT_FOUND": "The action was not accepted.",
    "ACTION_FAILED": "The action could not be completed.",
}

_view_store_path: Path | None = None
_plugin_registry: PluginRegistry | None = None


def configure_view_store(db_path: str | Path | None) -> None:
    """Point the shared view store at the runtime's main SQLite database.

    Args:
        db_path: Main database path, or None to reset to the default location.
    """
    global _view_store_path
    _view_store_path = Path(db_path) if db_path is not None else None


def configure_view_registry(registry: PluginRegistry | None) -> None:
    """Attach the runtime-owned plugin catalog used to resolve view owners.

    Args:
        registry: Plugin registry for the active runtime, or None to detach it.
    """
    global _plugin_registry
    _plugin_registry = registry


class ViewSpec(BaseModel):
    """Declare a plugin view and its permitted actions.

    The view's frontend bundle follows Dashboard Extension Protocol v1 asset
    rules: a content-addressed ``assets_manifest`` (``assets.v1.json``) that
    lists the module, styles, and supporting files.
    """

    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=VIEW_ID_RE)
    target: Literal["chat_message"] = "chat_message"
    title: str = Field(default="", max_length=80)
    description: str = Field(default="", max_length=500)
    icon: str | None = None
    version: int = Field(default=1, ge=1)
    actions: list[str] = Field(default_factory=list)
    module: str
    styles: list[str] = Field(default_factory=list)
    assets_manifest: str

    @field_validator("actions")
    @classmethod
    def validate_actions(cls, values: list[str]) -> list[str]:
        """Reject duplicate or malformed action IDs.

        Args:
            values: Declared action IDs.

        Returns:
            The validated action IDs.

        Raises:
            ValueError: If an action ID is malformed or repeated.
        """
        if len(values) != len(set(values)):
            raise ValueError("duplicate view action ID")
        for value in values:
            if not re.fullmatch(ACTION_ID_RE, value):
                raise ValueError(f"invalid view action ID: {value!r}")
        return values


def load_view_specs(metadata: Mapping[str, Any], plugin_root: Path) -> list[ViewSpec]:
    """Validate the ``views`` section of a plugin manifest.

    Args:
        metadata: Parsed ``metadata.yaml`` mapping.
        plugin_root: Resolved root directory of the plugin package.

    Returns:
        Declared view specifications in declaration order.

    Raises:
        ValueError: If a declaration is malformed, repeated, or its frontend
            bundle violates Protocol v1 asset rules.
    """
    raw = metadata.get("views")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("views must be a list")
    specs: list[ViewSpec] = []
    names: set[str] = set()
    for item in raw:
        spec = ViewSpec.model_validate(item)
        if spec.name in names:
            raise ValueError(f"duplicate view name: {spec.name!r}")
        names.add(spec.name)
        build_bundle_assets(
            plugin_root,
            module=spec.module,
            styles=spec.styles,
            assets_manifest=spec.assets_manifest,
        )
        specs.append(spec)
    return specs


class ViewResult(BaseModel):
    """Create a named card, or replace the current interaction's card data."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    data: dict[str, Any]
    text: str = ""
    title: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def validate_operation(self):
        """Keep creation and replacement semantics unambiguous.

        Returns:
            The validated result.

        Raises:
            ValueError: If creation lacks text or an update supplies text.
        """
        if self.name is not None and (not self.name or not self.text.strip()):
            raise ValueError("Creating a view requires a name and fallback text.")
        if self.name is None and self.text:
            raise ValueError("A view update cannot replace the tool's text result.")
        if self.name is None and self.title:
            raise ValueError("A view update cannot replace its title.")
        return self

    @field_validator("data")
    @classmethod
    def validate_data(cls, value: dict) -> dict:
        """Copy bounded JSON data before it enters persistent view state.

        Args:
            value: Plugin-supplied display data.

        Returns:
            An independent JSON-compatible object.

        Raises:
            ValueError: If the data is invalid or exceeds one MiB.
        """
        encoded = json.dumps(value, allow_nan=False, ensure_ascii=False)
        if len(encoded.encode()) > 1024 * 1024:
            raise ValueError("View data exceeds one MiB.")
        return json.loads(encoded)


class ViewActionRequest(BaseModel):
    """Untrusted input submitted by a view through the authenticated host."""

    model_config = ConfigDict(extra="forbid", strict=True)
    action_id: str = Field(min_length=1, max_length=200)
    interaction_id: str = Field(min_length=1, max_length=100)
    expected_revision: int = Field(ge=1)
    data: Any = None

    @field_validator("data")
    @classmethod
    def validate_data(cls, value: Any) -> Any:
        """Validate and copy JSON action input.

        Args:
            value: Client-supplied action arguments.

        Returns:
            JSON-compatible arguments.

        Raises:
            ValueError: If the input exceeds 64 KiB or is not JSON-compatible.
        """
        encoded = json.dumps(value, allow_nan=False, ensure_ascii=False)
        if len(encoded.encode()) > 65536:
            raise ValueError("Action data exceeds 64 KiB.")
        return json.loads(encoded)


class ViewError(ValueError):
    """An interaction failure safe to report to its originating view."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def resolve_view_spec(
    module: str,
    name: str,
    version: int | None = None,
    *,
    target: str | None = None,
    plugins: PluginRegistry | None = None,
) -> tuple[StarMetadata, ViewSpec]:
    """Resolve a view declaration from a currently enabled plugin.

    Args:
        module: Owning plugin module recorded by the host.
        name: Plugin-local view name.
        version: Required contract version, if restoring an existing instance.
        target: Exact host to validate, or None to select an interactive view.
        plugins: Runtime plugin registry; defaults to the configured registry.

    Returns:
        The plugin metadata and validated declaration.

    Raises:
        ViewError: If the plugin or view contract is unavailable.
    """
    registry = plugins if plugins is not None else _plugin_registry
    plugin = registry.get_by_module(module) if registry is not None else None
    if not plugin or not plugin.activated or plugin.star_cls is None:
        raise ViewError("VIEW_UNAVAILABLE", "The view's plugin is unavailable.")
    for spec in plugin.views:
        if spec.name != name:
            continue
        if target is not None and spec.target != target:
            raise ViewError(
                "VIEW_UNAVAILABLE",
                f"This view is not registered for {target}.",
            )
        if version is not None and version != spec.version:
            break
        return plugin, spec
    raise ViewError("VIEW_UNAVAILABLE", "The view or its version is unavailable.")


async def emit_view(
    event: AstrMessageEvent,
    module: str,
    result: ViewResult,
    *,
    plugins: PluginRegistry | None = None,
) -> bool:
    """Send a new card from either a tool or a message handler.

    Args:
        event: Source message event.
        module: Plugin module owning the handler.
        result: Named card creation result.
        plugins: Runtime plugin registry; defaults to the configured registry.

    Returns:
        Whether the destination platform can render interactive views.
    """
    if not result.name:
        raise ViewError("INVALID_INPUT", "Creating a view requires a view name.")
    _, spec = resolve_view_spec(module, result.name, plugins=plugins)
    if not event.platform_meta.support_ui_interaction:
        return False
    platform_id = event.get_platform_id()
    record = await asyncio.to_thread(
        view_store.create,
        module,
        spec,
        result,
        owner=event.get_sender_id(),
        session_id=event.get_extra("view_session_id", event.get_session_id()),
        platform_id=platform_id,
        history_platform_id=event.get_extra("view_history_platform_id", platform_id),
        run_id=str(event.message_obj.message_id),
    )
    await event.send(
        MessageChain(
            chain=[
                InteractiveView(
                    view_id=record["id"],
                    module=module,
                    name=spec.name,
                    version=spec.version,
                    title=result.title,
                    fallback_text=result.text,
                )
            ]
        )
    )
    return True


class ViewStore:
    """Persist view snapshots and reserve callbacks across workers."""

    def __init__(self, path: Path | None = None):
        self._path = path

    @property
    def path(self) -> Path:
        """Use the runtime database unless a separate view store was requested."""
        if self._path is not None:
            return self._path
        if _view_store_path is not None:
            return _view_store_path
        return Path(get_astrbot_data_path()) / "astrbot.db"

    @contextmanager
    def connect(self):
        """Open an autocommit connection to the view store.

        Yields:
            A connection with dictionary-style rows, closed on exit.
        """
        with closing(
            sqlite3.connect(self.path, timeout=30, isolation_level=None)
        ) as db:
            db.row_factory = sqlite3.Row
            yield db

    @contextmanager
    def transaction(self):
        """Run one write transaction that may span several statements.

        Yields:
            A connection inside an immediate write transaction.
        """
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    def ensure_schema(self) -> None:
        """Create the view tables for standalone stores and tests."""
        from sqlalchemy import create_engine
        from sqlmodel import SQLModel

        from astrbot.core.db.po.registry import import_all_models

        import_all_models()
        engine = create_engine(f"sqlite:///{self.path}")
        try:
            SQLModel.metadata.create_all(engine)
        finally:
            engine.dispose()

    def create(
        self,
        module: str,
        spec: ViewSpec,
        result: ViewResult,
        *,
        owner: str,
        session_id: str,
        platform_id: str,
        history_platform_id: str,
        run_id: str,
    ) -> dict:
        """Persist a card created by a plugin message or tool handler.

        Args:
            module: Owning plugin module.
            spec: Resolved view declaration.
            result: Validated card creation result.
            owner: Authenticated actor identifier.
            session_id: Session identifier for the card's history.
            platform_id: Unique platform adapter instance identifier.
            history_platform_id: Adapter's history namespace for the session.
            run_id: Originating request identifier before message binding.

        Returns:
            A serialized view snapshot.
        """
        record = {
            "id": uuid.uuid4().hex,
            "owner": owner,
            "session_id": session_id,
            "platform_id": platform_id,
            "history_platform_id": history_platform_id,
            "module": module,
            "name": spec.name,
            "version": spec.version,
            "revision": 1,
            "data": result.data,
            "text": result.text,
            "message_id": None,
            "run_id": run_id,
        }
        with self.transaction() as db:
            stored = {**record, "data": json.dumps(record["data"], ensure_ascii=False)}
            db.execute(
                "INSERT INTO interactive_views "
                "(id, owner, session_id, platform_id, history_platform_id, module, "
                "name, version, revision, data, text, message_id, run_id) "
                "VALUES (:id, :owner, :session_id, :platform_id, "
                ":history_platform_id, :module, :name, :version, :revision, :data, "
                ":text, :message_id, :run_id)",
                stored,
            )
        return record

    def get(self, view_id: str) -> dict[str, Any]:
        """Read a persisted snapshot.

        Args:
            view_id: Instance identifier.

        Returns:
            The stored record with decoded JSON data.

        Raises:
            ViewError: If the instance no longer exists.
        """
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM interactive_views WHERE id=?", (view_id,)
            ).fetchone()
        if not row:
            raise ViewError("VIEW_UNAVAILABLE", "This view is unavailable.")
        record = dict(row)
        record["data"] = json.loads(record["data"])
        return record

    def bind_message(
        self,
        view_id: str,
        message_id: str,
        *,
        platform_id: str,
        session_id: str,
        history_platform_id: str,
    ) -> None:
        """Bind the first persisted source message for a card.

        Args:
            view_id: Instance identifier.
            message_id: Saved message identifier.
            platform_id: Adapter instance that saved the message.
            session_id: Session that owns the message.
            history_platform_id: History namespace that contains the message.
        """
        with self.transaction() as db:
            db.execute(
                "UPDATE interactive_views SET message_id=? "
                "WHERE id=? AND message_id IS NULL "
                "AND platform_id=? AND session_id=? AND history_platform_id=?",
                (message_id, view_id, platform_id, session_id, history_platform_id),
            )

    def begin(self, view_id: str, request: ViewActionRequest) -> dict | None:
        """Reserve an action or return its already recorded outcome.

        Args:
            view_id: Authorized instance identifier.
            request: Validated action input.

        Returns:
            A previous result for a retry, otherwise None for a new reservation.

        Raises:
            ViewError: On conflicting, stale, running, or uncertain requests.
        """
        encoded = json.dumps(request.model_dump(), sort_keys=True, ensure_ascii=False)
        with self.transaction() as db:
            previous = db.execute(
                "SELECT * FROM interactive_view_actions WHERE view_id=? AND id=?",
                (view_id, request.interaction_id),
            ).fetchone()
            if previous:
                if previous["request"] != encoded:
                    raise ViewError(
                        "INVALID_INPUT",
                        "Interaction ID was reused with different input.",
                    )
                if previous["result"]:
                    return json.loads(previous["result"])
                raise ViewError(
                    self._pending_error_code(previous["started"]),
                    "This action has already been accepted.",
                )
            active = db.execute(
                "SELECT id,started FROM interactive_view_actions "
                "WHERE view_id=? AND status='running'",
                (view_id,),
            ).fetchone()
            if active:
                raise ViewError(
                    self._pending_error_code(active["started"]),
                    "Another action is still pending.",
                )
            row = db.execute(
                "SELECT revision FROM interactive_views WHERE id=?", (view_id,)
            ).fetchone()
            if not row:
                raise ViewError("VIEW_UNAVAILABLE", "This view is unavailable.")
            if row["revision"] != request.expected_revision:
                raise ViewError(
                    "REVISION_CONFLICT",
                    "The view has changed. Review it and try again.",
                )
            db.execute(
                "INSERT INTO interactive_view_actions "
                "(view_id, id, request, started, status, result) "
                "VALUES (?,?,?,?,?,NULL)",
                (view_id, request.interaction_id, encoded, time.time(), "running"),
            )
        return None

    @staticmethod
    def _pending_error_code(started: float) -> str:
        """Classify an unfinished reservation as in-progress or unknown."""
        if time.time() - started < _ACTION_TIMEOUT_SECONDS:
            return "ACTION_IN_PROGRESS"
        return "ACTION_OUTCOME_UNKNOWN"

    def finish(
        self,
        view_id: str,
        interaction_id: str,
        data: dict | None = None,
        error: dict | None = None,
    ) -> dict:
        """Commit an update and action outcome together.

        Args:
            view_id: Reserved view identifier.
            interaction_id: Accepted action identifier.
            data: Replacement snapshot, or None to preserve it.
            error: Safe failure details, or None on success.

        Returns:
            A replayable action receipt.
        """
        with self.transaction() as db:
            previous = db.execute(
                "SELECT result FROM interactive_view_actions WHERE view_id=? AND id=?",
                (view_id, interaction_id),
            ).fetchone()
            if previous and previous["result"]:
                return json.loads(previous["result"])
            if data is not None and error is None:
                db.execute(
                    "UPDATE interactive_views SET data=?,revision=revision+1 WHERE id=?",
                    (json.dumps(data, ensure_ascii=False), view_id),
                )
            row = db.execute(
                "SELECT data,revision FROM interactive_views WHERE id=?", (view_id,)
            ).fetchone()
            result: dict[str, Any] = {
                "view_id": view_id,
                "interaction_id": interaction_id,
                "error": error,
            }
            if row:
                result["snapshot"] = {
                    "data": json.loads(row["data"]),
                    "revision": row["revision"],
                }
            db.execute(
                "UPDATE interactive_view_actions SET status=?,result=? "
                "WHERE view_id=? AND id=?",
                (
                    "failed" if error else "completed",
                    json.dumps(result),
                    view_id,
                    interaction_id,
                ),
            )
        return result

    def action_outcome(self, view_id: str, interaction_id: str) -> dict:
        """Read an accepted action without executing plugin code again.

        Args:
            view_id: View identifier that accepted the action.
            interaction_id: Accepted action identifier.

        Returns:
            The replayable action receipt.

        Raises:
            ViewError: If the action is unknown or has no outcome yet.
        """
        with self.connect() as db:
            row = db.execute(
                "SELECT result,started FROM interactive_view_actions "
                "WHERE view_id=? AND id=?",
                (view_id, interaction_id),
            ).fetchone()
        if row is None:
            raise ViewError("ACTION_NOT_FOUND", "The action was not accepted.")
        if row["result"]:
            return json.loads(row["result"])
        raise ViewError(
            self._pending_error_code(row["started"]),
            "The action has no recorded outcome yet.",
        )

    def delete_session(self, platform_id: str, session_id: str) -> None:
        """Remove cards and action records belonging to a deleted session.

        Args:
            platform_id: Adapter instance that owns the session.
            session_id: Deleted chat or thread identifier.
        """
        with self.transaction() as db:
            db.execute(
                "DELETE FROM interactive_view_actions WHERE view_id IN "
                "(SELECT id FROM interactive_views WHERE platform_id=? AND session_id=?)",
                (platform_id, session_id),
            )
            db.execute(
                "DELETE FROM interactive_views WHERE platform_id=? AND session_id=?",
                (platform_id, session_id),
            )


view_store = ViewStore()
