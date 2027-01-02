from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import astrbot.core.message.interactive_ui as interactive_ui
from astrbot.api.event import filter
from astrbot.core.command import CommandCatalogStore
from astrbot.core.message.components import (
    InteractiveView,
    Json,
    UIInteraction,
    ViewContext,
)
from astrbot.core.message.interactive_ui import (
    ViewActionRequest,
    ViewError,
    ViewResult,
    ViewSpec,
    ViewStore,
    resolve_view_spec,
)
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.runtime_catalogs import RuntimeCatalogs
from astrbot.core.star.dashboard_extension import load_view_specs
from astrbot.core.star.filter.ui_action import UIActionFilter
from astrbot.core.star.star import PluginRegistry, StarMetadata
from astrbot.core.utils.active_event_registry import ActiveEventRegistry


def _write_asset(root: Path, relative: str, content: bytes) -> dict:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return {
        "path": relative,
        "sha256": hashlib.sha256(content).hexdigest(),
        "size": len(content),
    }


def _view_root(tmp_path: Path) -> Path:
    root = tmp_path / "plugin"
    root.mkdir()
    files = [
        _write_asset(root, "views/card/app.js", b"export default 1;\n"),
        _write_asset(root, "views/card/style.css", b"body { color: red; }\n"),
    ]
    (root / "views/card/assets.v1.json").write_text(
        json.dumps({"version": 1, "files": files}),
        encoding="utf-8",
    )
    return root


def _view_metadata() -> dict:
    return {
        "views": [
            {
                "name": "card",
                "title": "Card",
                "module": "views/card/app.js",
                "styles": ["views/card/style.css"],
                "assets_manifest": "views/card/assets.v1.json",
                "actions": ["approve", "reject"],
            }
        ]
    }


def _spec(**overrides) -> ViewSpec:
    values = {
        "name": "card",
        "module": "views/card/app.js",
        "styles": ["views/card/style.css"],
        "assets_manifest": "views/card/assets.v1.json",
        "actions": ["approve", "reject"],
    }
    values.update(overrides)
    return ViewSpec(**values)


def _registry(
    spec: ViewSpec | None = None, *, activated: bool = True
) -> PluginRegistry:
    registry = PluginRegistry()
    metadata = StarMetadata(
        name="plugin",
        display_name="Plugin",
        module_path="tests.plugin",
        star_cls=object(),
        activated=activated,
        views=[spec or _spec()],
    )
    registry.publish(metadata)
    return registry


def _store(tmp_path: Path) -> ViewStore:
    store = ViewStore(tmp_path / "views.db")
    store.ensure_schema()
    return store


def _create_view(store: ViewStore, spec: ViewSpec | None = None) -> dict:
    return store.create(
        "tests.plugin",
        spec or _spec(),
        ViewResult(name="card", data={"count": 1}, text="Fallback", title="Card"),
        owner="alice",
        session_id="session-1",
        platform_id="webchat",
        history_platform_id="webchat",
        run_id="run-1",
    )


def _action_request(view_id: str, **overrides) -> ViewActionRequest:
    values = {
        "action_id": "approve",
        "interaction_id": "interaction-1",
        "expected_revision": 1,
    }
    values.update(overrides)
    return ViewActionRequest(**values)


class CollectingEvent(AstrMessageEvent):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sent = []

    async def send(self, message):
        self.sent.append(message)


def _make_event(
    components: list,
    *,
    support_ui: bool = True,
    platform_id: str = "webchat",
) -> CollectingEvent:
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.group_id = ""
    message.session_id = "session-1"
    message.message_id = "message-1"
    message.self_id = "bot"
    message.sender = MessageMember(user_id="alice", nickname="Alice")
    message.message = components
    message.message_str = ""
    return CollectingEvent(
        message_str="",
        message_obj=message,
        platform_meta=PlatformMetadata(
            name="webchat",
            description="webchat",
            id=platform_id,
            support_ui_interaction=support_ui,
        ),
        session_id="session-1",
    )


def _ui_interaction(view_id: str, *, revision: int = 1) -> UIInteraction:
    return UIInteraction(
        action_id="approve",
        interaction_id="interaction-1",
        data={"choice": "yes"},
        source_message_id="42",
        view=ViewContext(
            id=view_id,
            name="card",
            version=1,
            revision=revision,
            data={"count": 1},
        ),
    )


def test_load_view_specs_validates_declarations(tmp_path: Path) -> None:
    root = _view_root(tmp_path)

    specs = load_view_specs(_view_metadata(), root)

    assert [spec.name for spec in specs] == ["card"]
    assert specs[0].actions == ["approve", "reject"]
    assert load_view_specs({}, root) == []

    with pytest.raises(ValueError, match="views must be a list"):
        load_view_specs({"views": {}}, root)
    with pytest.raises(ValueError, match="duplicate view name"):
        load_view_specs(
            {"views": [*_view_metadata()["views"], *_view_metadata()["views"]]},
            root,
        )
    with pytest.raises(ValueError, match="duplicate view action ID"):
        load_view_specs(
            {
                "views": [
                    {**_view_metadata()["views"][0], "actions": ["approve", "approve"]}
                ]
            },
            root,
        )
    with pytest.raises(ValueError, match="invalid view action ID"):
        load_view_specs(
            {"views": [{**_view_metadata()["views"][0], "actions": ["Bad Action"]}]},
            root,
        )
    with pytest.raises(ValueError):
        load_view_specs(
            {"views": [{**_view_metadata()["views"][0], "target": "workbench"}]},
            root,
        )
    with pytest.raises(ValueError):
        load_view_specs(
            {
                "views": [
                    {
                        **_view_metadata()["views"][0],
                        "module": "views/card/missing.js",
                    }
                ]
            },
            root,
        )


def test_view_result_and_action_request_validation() -> None:
    created = ViewResult(name="card", data={"a": 1}, text="Fallback", title="Card")
    assert created.data == {"a": 1}

    with pytest.raises(ValueError, match="name and fallback text"):
        ViewResult(name="card", data={}, text="  ")
    with pytest.raises(ValueError, match="cannot replace the tool's text"):
        ViewResult(name=None, data={}, text="hello")
    with pytest.raises(ValueError, match="cannot replace its title"):
        ViewResult(name=None, data={}, title="Title")
    with pytest.raises(ValueError, match="one MiB"):
        ViewResult(name="card", data={"blob": "x" * (1024 * 1024 + 1)}, text="t")

    request = _action_request("view-1", data={"value": 1})
    assert request.data == {"value": 1}
    with pytest.raises(ValueError):
        _action_request("view-1", extra="nope")
    with pytest.raises(ValueError):
        _action_request("view-1", expected_revision="1")
    with pytest.raises(ValueError, match="64 KiB"):
        ViewActionRequest(
            action_id="approve",
            interaction_id="interaction-1",
            expected_revision=1,
            data="x" * (65536 + 1),
        )


def test_resolve_view_spec_checks_plugin_target_and_version() -> None:
    registry = _registry()

    plugin, spec = resolve_view_spec(
        "tests.plugin",
        "card",
        target="chat_message",
        plugins=registry,
    )

    assert plugin.name == "plugin"
    assert spec.name == "card"

    with pytest.raises(ViewError) as missing_plugin:
        resolve_view_spec("tests.missing", "card", plugins=registry)
    assert missing_plugin.value.code == "VIEW_UNAVAILABLE"

    with pytest.raises(ViewError) as wrong_target:
        resolve_view_spec(
            "tests.plugin",
            "card",
            target="workbench",
            plugins=registry,
        )
    assert wrong_target.value.code == "VIEW_UNAVAILABLE"

    with pytest.raises(ViewError):
        resolve_view_spec("tests.plugin", "card", version=2, plugins=registry)

    inactive = _registry(activated=False)
    with pytest.raises(ViewError):
        resolve_view_spec("tests.plugin", "card", plugins=inactive)


@pytest.mark.asyncio
async def test_emit_view_persists_and_sends_reference(
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(interactive_ui, "view_store", store)

    event = _make_event([])
    result = ViewResult(name="card", data={"count": 2}, text="Fallback", title="T")
    emitted = await interactive_ui.emit_view(
        event,
        "tests.plugin",
        result,
        plugins=_registry(),
    )

    assert emitted is True
    assert len(event.sent) == 1
    component = event.sent[0].chain[0]
    assert isinstance(component, InteractiveView)
    assert component.name == "card"
    assert component.fallback_text == "Fallback"
    record = store.get(component.view_id)
    assert record["owner"] == "alice"
    assert record["data"] == {"count": 2}
    assert record["platform_id"] == "webchat"

    unsupported = _make_event([], support_ui=False)
    assert (
        await interactive_ui.emit_view(
            unsupported,
            "tests.plugin",
            result,
            plugins=_registry(),
        )
        is False
    )
    assert unsupported.sent == []

    with pytest.raises(ViewError, match="requires a view name"):
        await interactive_ui.emit_view(
            event,
            "tests.plugin",
            ViewResult(name=None, data={}),
            plugins=_registry(),
        )


def test_view_store_lifecycle_and_replay(tmp_path: Path, monkeypatch) -> None:
    store = _store(tmp_path)
    record = _create_view(store)
    view_id = record["id"]

    assert store.get(view_id)["data"] == {"count": 1}
    store.bind_message(
        view_id,
        "77",
        platform_id="webchat",
        session_id="session-1",
        history_platform_id="webchat",
    )
    store.bind_message(
        view_id,
        "88",
        platform_id="webchat",
        session_id="session-1",
        history_platform_id="webchat",
    )
    assert store.get(view_id)["message_id"] == "77"

    request = _action_request(view_id)
    assert store.begin(view_id, request) is None

    with pytest.raises(ViewError) as in_progress:
        store.begin(view_id, request)
    assert in_progress.value.code == "ACTION_IN_PROGRESS"

    with pytest.raises(ViewError) as different_input:
        store.begin(view_id, _action_request(view_id, data={"other": True}))
    assert different_input.value.code == "INVALID_INPUT"

    with pytest.raises(ViewError) as not_found:
        store.action_outcome(view_id, "interaction-1")
    assert not_found.value.code == "ACTION_IN_PROGRESS"

    receipt = store.finish(view_id, "interaction-1", {"count": 2})
    assert receipt["snapshot"] == {"revision": 2, "data": {"count": 2}}
    assert receipt["error"] is None
    assert store.get(view_id)["revision"] == 2
    assert store.finish(view_id, "interaction-1", {"count": 9}) == receipt
    assert store.action_outcome(view_id, "interaction-1") == receipt
    assert store.begin(view_id, request) == receipt

    with pytest.raises(ViewError) as conflict:
        store.begin(
            view_id,
            _action_request(
                view_id, interaction_id="interaction-2", expected_revision=1
            ),
        )
    assert conflict.value.code == "REVISION_CONFLICT"

    with pytest.raises(ViewError) as missing_action:
        store.action_outcome(view_id, "missing")
    assert missing_action.value.code == "ACTION_NOT_FOUND"

    failed_request = _action_request(
        view_id,
        interaction_id="interaction-3",
        expected_revision=2,
    )
    assert store.begin(view_id, failed_request) is None
    failed = store.finish(
        view_id,
        "interaction-3",
        {"count": 5},
        error={"code": "ACTION_FAILED", "message": "failed"},
    )
    assert failed["error"]["code"] == "ACTION_FAILED"
    assert store.get(view_id)["data"] == {"count": 2}
    assert store.get(view_id)["revision"] == 2

    with pytest.raises(ViewError) as missing_view:
        store.get("missing")
    assert missing_view.value.code == "VIEW_UNAVAILABLE"


def test_view_store_rejects_second_running_action_and_purges_sessions(
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = _store(tmp_path)
    record = _create_view(store)
    view_id = record["id"]
    assert store.begin(view_id, _action_request(view_id)) is None

    with pytest.raises(ViewError) as busy:
        store.begin(
            view_id,
            _action_request(view_id, interaction_id="interaction-2"),
        )
    assert busy.value.code == "ACTION_IN_PROGRESS"

    clock = [interactive_ui.time.time()]
    monkeypatch.setattr(interactive_ui.time, "time", lambda: clock[0])
    clock[0] += 181
    with pytest.raises(ViewError) as unknown:
        store.action_outcome(view_id, "interaction-1")
    assert unknown.value.code == "ACTION_OUTCOME_UNKNOWN"
    with pytest.raises(ViewError) as unknown_begin:
        store.begin(
            view_id,
            _action_request(view_id, interaction_id="interaction-3"),
        )
    assert unknown_begin.value.code == "ACTION_OUTCOME_UNKNOWN"

    with pytest.raises(ViewError) as missing_view:
        store.begin("missing", _action_request("missing"))
    assert missing_view.value.code == "VIEW_UNAVAILABLE"

    store.delete_session("webchat", "session-1")
    with pytest.raises(ViewError):
        store.get(view_id)
    store.delete_session("webchat", "session-1")


def test_ui_action_filter_matches_and_decorator_registers() -> None:
    interaction = _ui_interaction("view-1")

    class Event:
        def get_ui_interaction(self):
            return interaction

    event = Event()
    assert UIActionFilter().filter(event, {})
    assert UIActionFilter("approve").filter(event, {})
    assert not UIActionFilter("reject").filter(event, {})

    @filter.ui_action("approve")
    async def handler(event):
        return None

    declaration = getattr(handler, "__astrbot_handler_declaration__")
    assert any(isinstance(item, UIActionFilter) for item in declaration.event_filters)


def test_event_view_result_requires_interaction_for_updates() -> None:
    event = _make_event([])

    created = event.view_result(name="card", data={"a": 1}, text="Fallback")
    assert created.name == "card"
    with pytest.raises(ValueError, match="requires a UI interaction"):
        event.view_result(data={"a": 2})

    interaction_event = _make_event([_ui_interaction("view-1")])
    updated = interaction_event.view_result(data={"a": 3})
    assert updated.name is None
    assert updated.data == {"a": 3}
    with pytest.raises(ValueError):
        interaction_event.view_result(data={"a": 3}, text="text")
    with pytest.raises(ValueError):
        event.view_result(name="card", data={}, text="")


async def _make_waking_stage(handlers: list) -> object:
    from astrbot.core.pipeline.waking_check.stage import WakingCheckStage

    config = {
        "command_prefixes": ["/"],
        "plugin_set": ["*"],
        "platform_settings": {
            "no_permission_reply": True,
            "ignore_bot_self_message": False,
            "ignore_at_all": False,
            "unique_session": False,
        },
        "llm_access": {
            "prefixes": ["/"],
            "private": "prefix",
            "group": "prefix",
            "reply_to_bot": False,
        },
    }
    stage = WakingCheckStage()
    catalogs = RuntimeCatalogs()
    await stage.initialize(
        SimpleNamespace(
            astrbot_config=config,
            astrbot_config_id="default",
            plugin_catalog=SimpleNamespace(
                get_command_catalog=lambda *_args: CommandCatalogStore(),
            ),
            preferences=SimpleNamespace(
                get_async=AsyncMock(return_value={"session_enabled": True})
            ),
            handlers=SimpleNamespace(
                get_handlers_by_event_type=lambda *_args, **_kwargs: list(handlers),
            ),
            plugins=catalogs.plugins,
        )
    )
    stage.session_plugins.filter_handlers_by_session = AsyncMock(
        side_effect=lambda _, value: value
    )
    return stage


def _handler(module: str, event_filter, name: str):
    return SimpleNamespace(
        event_filters=[event_filter],
        handler_module_path=module,
        handler_full_name=f"{module}.{name}",
        handler_name=name,
        handler=MagicMock(),
    )


@pytest.mark.asyncio
async def test_ui_action_waking_check_selects_owning_plugin_handlers() -> None:
    ordinary_filter = MagicMock()
    ordinary_filter.filter.return_value = True
    ordinary = _handler("tests.other", ordinary_filter, "ordinary")
    owner_handler = _handler("tests.plugin", UIActionFilter("approve"), "approve")
    other_plugin = _handler("tests.other", UIActionFilter(), "other")
    stage = await _make_waking_stage([ordinary, owner_handler, other_plugin])
    event = _make_event([_ui_interaction("view-1")])
    event.set_extra("ui_plugin_module", "tests.plugin")

    await stage.process(event)

    ordinary_filter.filter.assert_not_called()
    assert event.get_extra("activated_handlers") == [owner_handler]
    assert event.get_extra("should_run_llm") is False
    assert event.get_extra("route_kind") == "passthrough"
    assert event.get_extra("wake_reasons") == {"ui_action", "plugin_handler"}
    assert event.is_wake is True
    assert event.message_str == ""


@pytest.mark.asyncio
async def test_ui_action_process_stage_commits_update_and_receipt(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from astrbot.core.pipeline.process_stage import stage as process_stage_module

    store = _store(tmp_path)
    record = _create_view(store)
    view_id = record["id"]
    store.begin(view_id, _action_request(view_id))
    monkeypatch.setattr(process_stage_module, "view_store", store)

    class StarSubStage:
        def __init__(self, results):
            self.results = results
            self.calls = 0

        async def process(self, event):
            self.calls += 1
            for result in self.results:
                yield result

    class AgentSubStage:
        def __init__(self):
            self.calls = 0

        async def process(self, event):
            self.calls += 1
            yield None

    stage = process_stage_module.ProcessStage.__new__(process_stage_module.ProcessStage)
    stage.ctx = SimpleNamespace(plugins=_registry())
    stage.star_request_sub_stage = StarSubStage(
        [ViewResult(name=None, data={"count": 7})]
    )
    stage.agent_sub_stage = AgentSubStage()
    event = _make_event([_ui_interaction(view_id)])
    event.set_extra("ui_plugin_module", "tests.plugin")
    event.set_extra("activated_handlers", [SimpleNamespace(name="approve")])

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    assert event.get_extra("ui_action_acknowledged") is True
    component = event.sent[0].chain[0]
    assert isinstance(component, Json)
    assert component.data["snapshot"] == {"data": {"count": 7}, "revision": 2}
    assert component.data["error"] is None
    assert event.sent[0].type == "ui_action_result"
    assert store.get(view_id)["data"] == {"count": 7}
    assert stage.agent_sub_stage.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "results",
    [
        [],
        [ViewResult(name=None, data={"a": 1}), ViewResult(name=None, data={"a": 2})],
    ],
)
async def test_ui_action_process_stage_reports_failures(
    tmp_path: Path,
    monkeypatch,
    results,
) -> None:
    from astrbot.core.pipeline.process_stage import stage as process_stage_module

    store = _store(tmp_path)
    record = _create_view(store)
    view_id = record["id"]
    store.begin(view_id, _action_request(view_id))
    monkeypatch.setattr(process_stage_module, "view_store", store)

    class StarSubStage:
        def __init__(self, items):
            self.items = items

        async def process(self, event):
            for item in self.items:
                yield item

    class AgentSubStage:
        async def process(self, event):
            if False:
                yield None

    stage = process_stage_module.ProcessStage.__new__(process_stage_module.ProcessStage)
    stage.ctx = SimpleNamespace(plugins=_registry())
    stage.star_request_sub_stage = StarSubStage(results)
    stage.agent_sub_stage = AgentSubStage()
    event = _make_event([_ui_interaction(view_id)])
    event.set_extra("ui_plugin_module", "tests.plugin")
    event.set_extra("activated_handlers", [SimpleNamespace(name="approve")])
    if not results:
        event.set_extra(
            "ui_action_error",
            {"code": "INVALID_INPUT", "message": "bad"},
        )

    yielded = [item async for item in stage.process(event)]

    assert yielded == []
    receipt = event.sent[0].chain[0].data
    assert event.get_extra("ui_action_acknowledged") is True
    if not results:
        assert receipt["error"] == {"code": "INVALID_INPUT", "message": "bad"}
        assert store.get(view_id)["data"] == {"count": 1}
    else:
        assert receipt["error"]["code"] == "ACTION_FAILED"
        assert store.get(view_id)["revision"] == 1


@pytest.mark.asyncio
async def test_ui_action_process_stage_exception_reports_action_failed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from astrbot.core.pipeline.process_stage import stage as process_stage_module

    store = _store(tmp_path)
    record = _create_view(store)
    view_id = record["id"]
    store.begin(view_id, _action_request(view_id))
    monkeypatch.setattr(process_stage_module, "view_store", store)

    class StarSubStage:
        async def process(self, event):
            raise RuntimeError("secret token=abc")
            yield

    stage = process_stage_module.ProcessStage.__new__(process_stage_module.ProcessStage)
    stage.ctx = SimpleNamespace(plugins=_registry())
    stage.star_request_sub_stage = StarSubStage()
    stage.agent_sub_stage = MagicMock()
    event = _make_event([_ui_interaction(view_id)])
    event.set_extra("ui_plugin_module", "tests.plugin")
    event.set_extra("activated_handlers", [SimpleNamespace(name="approve")])

    _ = [item async for item in stage.process(event)]

    receipt = event.sent[0].chain[0].data
    assert receipt["error"] == {
        "code": "ACTION_FAILED",
        "message": "The plugin action failed or timed out.",
    }


@pytest.mark.asyncio
async def test_scheduler_settles_unacknowledged_ui_interaction(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import astrbot.core.pipeline.scheduler as scheduler_module

    store = _store(tmp_path)
    record = _create_view(store)
    view_id = record["id"]
    store.begin(view_id, _action_request(view_id))
    monkeypatch.setattr(scheduler_module, "view_store", store)
    scheduler = PipelineScheduler(MagicMock())
    scheduler.ctx = SimpleNamespace(
        execution_context=SimpleNamespace(
            active_event_registry=ActiveEventRegistry(),
        )
    )

    event = _make_event([_ui_interaction(view_id)])
    await scheduler._settle_ui_interaction(event)
    assert event.sent[0].type == "ui_action_result"
    assert event.sent[0].chain[0].data["error"]["code"] == "ACTION_FAILED"

    acknowledged = _make_event([_ui_interaction(view_id)])
    acknowledged.set_extra("ui_action_acknowledged", True)
    await scheduler._settle_ui_interaction(acknowledged)
    assert acknowledged.sent == []

    ordinary = _make_event([])
    await scheduler._settle_ui_interaction(ordinary)
    assert ordinary.sent == []


@pytest.mark.asyncio
async def test_ui_action_process_stage_keeps_deadline_per_action(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import asyncio

    from astrbot.core.pipeline.process_stage import stage as process_stage_module

    store = _store(tmp_path)
    first_record = _create_view(store)
    second_record = _create_view(store)
    store.begin(first_record["id"], _action_request(first_record["id"]))
    store.begin(second_record["id"], _action_request(second_record["id"]))
    monkeypatch.setattr(process_stage_module, "view_store", store)

    clock = [100.0]
    timeouts: list[float] = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class FakeLoop:
        def time(self) -> float:
            return clock[0]

    class AsyncioProxy:
        def get_running_loop(self) -> FakeLoop:
            return FakeLoop()

        def wait_for(self, awaitable, **kwargs):
            timeouts.append(kwargs["timeout"])
            return asyncio.wait_for(awaitable, **kwargs)

        def __getattr__(self, name):
            return getattr(asyncio, name)

    class StarSubStage:
        async def process(self, event):
            if event.get_ui_interaction().view.id == first_record["id"]:
                first_started.set()
                await release_first.wait()
            yield ViewResult(name=None, data={"count": 2})

    class AgentSubStage:
        async def process(self, event):
            if False:
                yield None

    stage = process_stage_module.ProcessStage.__new__(process_stage_module.ProcessStage)
    stage.ctx = SimpleNamespace(plugins=_registry())
    stage.star_request_sub_stage = StarSubStage()
    stage.agent_sub_stage = AgentSubStage()
    monkeypatch.setattr(process_stage_module, "asyncio", AsyncioProxy())

    first_event = _make_event([_ui_interaction(first_record["id"])])
    second_event = _make_event([_ui_interaction(second_record["id"])])
    for event in (first_event, second_event):
        event.set_extra("ui_plugin_module", "tests.plugin")
        event.set_extra("activated_handlers", [SimpleNamespace(name="approve")])

    async def consume(event) -> None:
        async for _ in stage._process_ui_interaction(event):
            pass

    first_task = asyncio.create_task(consume(first_event))
    await asyncio.wait_for(first_started.wait(), timeout=1.0)
    clock[0] = 200.0
    second_task = asyncio.create_task(consume(second_event))
    await asyncio.wait_for(second_task, timeout=1.0)
    release_first.set()
    await asyncio.wait_for(first_task, timeout=1.0)

    assert timeouts[0] == 120.0
    assert timeouts[-1] == 20.0
    assert first_event.get_extra("ui_action_acknowledged") is True
    assert second_event.get_extra("ui_action_acknowledged") is True
    assert store.get(first_record["id"])["data"] == {"count": 2}
    assert store.get(second_record["id"])["data"] == {"count": 2}
