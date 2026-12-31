"""Forward-only migrations for the core configuration file.

The config store is a JSON document, so its applied state is a single
monotonic ``schema_revision`` integer kept inside the document, with the same
semantics as the SQLite ledger. Steps are conservative: an old flat key is
moved to its grouped location only when the grouped key is absent, so a user's
value survives the rename.
"""

from __future__ import annotations

from astrbot.core.astr_agent_runtime.computer.local_policy import default_policy_dict

CONFIG_SCHEMA_REVISION = 16


class ConfigMigrationError(RuntimeError):
    """Raised when the configuration cannot be migrated safely."""


# Flat key -> (group, grouped key)
_FLAT_KEY_MOVES: dict[str, tuple[str, str]] = {
    "log_level": ("log", "level"),
    "log_file_enable": ("log", "file_enable"),
    "log_file_path": ("log", "file_path"),
    "log_file_max_mb": ("log", "file_max_mb"),
    "trace_enable": ("trace", "enable"),
    "trace_log_enable": ("trace", "log_enable"),
    "trace_log_path": ("trace", "log_path"),
    "trace_log_max_mb": ("trace", "log_max_mb"),
    "t2i_word_threshold": ("t2i", "word_threshold"),
    "t2i_use_file_service": ("t2i", "use_file_service"),
    "t2i_active_template": ("t2i", "active_template"),
    "t2i_forward_card": ("t2i", "forward_card"),
    "kb_names": ("knowledge_base", "names"),
    "kb_fusion_top_k": ("knowledge_base", "fusion_top_k"),
    "kb_final_top_k": ("knowledge_base", "final_top_k"),
    "kb_agentic_mode": ("knowledge_base", "agentic_mode"),
}

_GROUPS = ("log", "trace", "t2i", "knowledge_base")


def _migrate_flat_to_grouped(conf: dict) -> bool:
    """Move flat keys into their grouped sections, preserving values."""
    changed = False
    grouped: dict[str, dict] = {}
    for group in _GROUPS:
        parent = conf.get(group)
        grouped[group] = dict(parent) if isinstance(parent, dict) else {}

    # The pre-grouping t2i flag was a top-level bool.
    if isinstance(conf.get("t2i"), bool):
        if grouped["t2i"].get("enable") is None:
            grouped["t2i"]["enable"] = conf.pop("t2i")
        else:
            conf.pop("t2i")
        changed = True

    for old_key, (group, new_key) in _FLAT_KEY_MOVES.items():
        if old_key not in conf:
            continue
        # A grouped key that is null counts as unset: keep the legacy value.
        if grouped[group].get(new_key) is None:
            grouped[group][new_key] = conf.pop(old_key)
        else:
            conf.pop(old_key)
        changed = True

    if not changed:
        return False

    for group in _GROUPS:
        if grouped[group]:
            conf[group] = grouped[group]
    return True


def _migrate_retired_gemini_embedding_model(conf: dict) -> bool:
    """Replace the retired Gemini embedding model in saved provider configs."""
    providers = conf.get("provider")
    if not isinstance(providers, list):
        return False

    changed = False
    for provider in providers:
        if not isinstance(provider, dict):
            continue
        if (
            provider.get("type") == "gemini_embedding"
            and provider.get("embedding_model") == "gemini-embedding-exp-03-07"
        ):
            provider["embedding_model"] = "gemini-embedding-001"
            changed = True
    return changed


def _migrate_trace_storage(conf: dict) -> bool:
    """Move trace file settings to the bounded SQLite storage budget."""
    trace = conf.get("trace")
    if not isinstance(trace, dict):
        return False
    old_keys = ("log_enable", "log_path", "log_max_mb")
    if not any(key in trace for key in old_keys):
        return False
    size = trace.get("log_max_mb")
    if trace.get("db_max_mb") is None:
        trace["db_max_mb"] = (
            size * 4
            if isinstance(size, int) and not isinstance(size, bool) and size > 0
            else 80
        )
    trace.setdefault("db_path", "logs/traces.db")
    trace.setdefault("retention_days", 7)
    for key in old_keys:
        trace.pop(key, None)
    return True


def _migrate_retired_computer_use_runtime(conf: dict) -> bool:
    """Fail closed after removing the remote sandbox runtimes."""
    changed = False
    provider_settings = conf.get("provider_settings")
    if isinstance(provider_settings, dict):
        if provider_settings.get("computer_use_runtime") == "sandbox":
            provider_settings["computer_use_runtime"] = "none"
            changed = True
        if "sandbox" in provider_settings:
            provider_settings.pop("sandbox", None)
            changed = True

    btw = conf.get("btw")
    work_loop = btw.get("work_loop") if isinstance(btw, dict) else None
    if (
        isinstance(work_loop, dict)
        and work_loop.get("computer_use_runtime") == "sandbox"
    ):
        work_loop["computer_use_runtime"] = "none"
        changed = True
    return changed


def _migrate_local_sandbox_policy(conf: dict) -> bool:
    """Replace the flat Local network switch with the nested policy shape.

    A legacy ``allow_network=true`` value restored full host reachability, so it
    becomes ``unrestricted`` with both address guards enabled. ``false`` and
    missing values become ``off``. Saved execution/scope values and already
    nested fields are preserved, and the old key is always removed.
    """
    provider_settings = conf.get("provider_settings")
    if not isinstance(provider_settings, dict):
        return False
    permissions = provider_settings.get("computer_use_local_permissions")
    if not isinstance(permissions, dict):
        return False

    changed = False
    for role in ("member", "admin"):
        raw = permissions.get(role)
        if not isinstance(raw, dict):
            continue
        legacy_present = "allow_network" in raw
        legacy_value = raw.pop("allow_network", None) is True
        defaults = default_policy_dict(role)
        network = raw.get("network")
        if not isinstance(network, dict):
            network = defaults["network"]
            if legacy_present:
                network = {
                    **network,
                    "mode": "unrestricted" if legacy_value else "off",
                    "allow_private_network": legacy_value,
                    "allow_loopback": legacy_value,
                }
            raw["network"] = network
            changed = True
        elif legacy_present and network.get("mode") is None:
            network["mode"] = "unrestricted" if legacy_value else "off"
            if network.get("allow_private_network") is None:
                network["allow_private_network"] = legacy_value
            if network.get("allow_loopback") is None:
                network["allow_loopback"] = legacy_value
            changed = True

        filesystem = raw.get("filesystem")
        if not isinstance(filesystem, dict):
            raw["filesystem"] = defaults["filesystem"]
            changed = True
        unix_sockets = raw.get("unix_sockets")
        if not isinstance(unix_sockets, dict):
            sockets = defaults["unix_sockets"]
            if legacy_present:
                sockets = {
                    **sockets,
                    "mode": "allow_all" if legacy_value else "deny",
                    "allowed_paths": [],
                }
            raw["unix_sockets"] = sockets
            changed = True
        if legacy_present:
            changed = True
    return changed


def _migrate_removed_qqofficial_use_markdown(conf: dict) -> bool:
    """Drop the removed QQ Official adapter use_markdown option."""
    platforms = conf.get("platform")
    if not isinstance(platforms, list):
        return False

    changed = False
    for platform_config in platforms:
        if (
            isinstance(platform_config, dict)
            and platform_config.get("type") in {"qq_official", "qq_official_webhook"}
            and "use_markdown" in platform_config
        ):
            platform_config.pop("use_markdown")
            changed = True
    return changed


def _migrate_removed_platform_logo_token(conf: dict) -> bool:
    """Drop the removed UI-only platform logo_token field from saved configs."""
    platforms = conf.get("platform")
    if not isinstance(platforms, list):
        return False

    changed = False
    for platform_config in platforms:
        if isinstance(platform_config, dict) and "logo_token" in platform_config:
            platform_config.pop("logo_token")
            changed = True
    return changed


def _migrate_removed_runner_compression_options(conf: dict) -> bool:
    """Drop retired local agent-runner compression options from saved configs."""
    agent_runner = conf.get("agent_runner")
    if not isinstance(agent_runner, dict):
        return False
    runner_config = agent_runner.get("config")
    if not isinstance(runner_config, dict):
        return False
    compression = runner_config.get("compression")
    if not isinstance(compression, dict):
        return False

    changed = False
    for key in ("max_turns", "trim_turns", "overflow_strategy"):
        if key in compression:
            compression.pop(key)
            changed = True
    return changed


def _migrate_dashboard_max_content_length_mb(conf: dict) -> bool:
    """Give the Dashboard request body limit a valid positive MB value."""
    dashboard = conf.get("dashboard")
    if not isinstance(dashboard, dict):
        return False
    value = dashboard.get("max_content_length_mb")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        dashboard["max_content_length_mb"] = 512
        return True
    return False


def _migrate_removed_gemini_thinking_budget(conf: dict) -> bool:
    """Drop the retired Gemini 2.x thinking-budget key from saved providers.

    Google Gemini settings live on provider source entries, while explicit
    provider entries can carry the same key, so both lists are cleaned.
    """
    changed = False
    for key in ("provider", "provider_sources"):
        entries = conf.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            thinking = entry.get("gm_thinking_config")
            if isinstance(thinking, dict) and "budget" in thinking:
                thinking.pop("budget")
                changed = True
    return changed


def _migrate_prompt_cache_key_opt_in(conf: dict) -> bool:
    """Materialize the new prompt_cache_key switch on saved chat sources.

    The runtime treats a missing switch as enabled only for the official
    OpenAI provider, so writing that default explicitly keeps saved
    configurations on the same behavior while letting the Dashboard show the
    effective value.
    """
    changed = False
    for key in ("provider", "provider_sources"):
        entries = conf.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if (
                isinstance(entry, dict)
                and entry.get("type") == "openai_chat_completions"
                and "enable_prompt_cache_key" not in entry
            ):
                entry["enable_prompt_cache_key"] = entry.get("provider") == "openai"
                changed = True
    return changed


def _migrate_tool_history_compress_defaults(conf: dict) -> bool:
    """Materialize the old-turn compression defaults on saved tool policies.

    The runtime treats missing keys as disabled with a three-round keep window
    and a five-round staircase, so writing those defaults explicitly keeps the
    saved document equivalent while letting settings show the effective values.
    """
    settings = conf.get("provider_settings")
    if not isinstance(settings, dict):
        return False
    policy = settings.get("tool_history_policy")
    if not isinstance(policy, dict):
        return False
    changed = False
    defaults = {
        "compress_old_turns": False,
        "keep_recent_turns": 3,
        "compress_batch_size": 5,
    }
    for key, value in defaults.items():
        if key not in policy:
            policy[key] = value
            changed = True
    return changed


def _migrate_night_compact_defaults(conf: dict) -> bool:
    """Materialize nightly idle compaction defaults on saved local runners.

    Nightly compaction is off by default; writing the defaults keeps the saved
    document equivalent while letting settings show the effective values.
    """
    agent_runner = conf.get("agent_runner")
    if not isinstance(agent_runner, dict):
        return False
    if agent_runner.get("runner_type", "local") != "local":
        return False
    config = agent_runner.get("config")
    if not isinstance(config, dict):
        return False
    upkeep = config.get("upkeep")
    if not isinstance(upkeep, dict):
        upkeep = {}
        config["upkeep"] = upkeep
    night_compact = upkeep.get("night_compact")
    if not isinstance(night_compact, dict):
        night_compact = {}
        upkeep["night_compact"] = night_compact
    changed = False
    defaults = {"enable": False, "hour": 3, "threshold_ratio": 0.8}
    for key, value in defaults.items():
        if key not in night_compact:
            night_compact[key] = value
            changed = True
    return changed


def _migrate_tool_search_defaults(conf: dict) -> bool:
    """Materialize deferred tool discovery defaults on saved local runners.

    Discovery is configured by threshold, result count, and the builtin
    auto-load switch. Writing the defaults keeps the saved document equivalent
    while letting settings show the effective values.
    """
    agent_runner = conf.get("agent_runner")
    if not isinstance(agent_runner, dict):
        return False
    if agent_runner.get("runner_type", "local") != "local":
        return False
    config = agent_runner.get("config")
    if not isinstance(config, dict):
        return False
    misc = config.get("misc")
    if not isinstance(misc, dict):
        misc = {}
        config["misc"] = misc
    changed = False
    defaults = {
        "tool_search_threshold": 25,
        "tool_search_max_results": 5,
        "tool_search_auto_load_builtin": True,
    }
    for key, value in defaults.items():
        if key not in misc:
            misc[key] = value
            changed = True
    return changed


def _migrate_add_permission_rules(conf: dict) -> bool:
    """Ensure the sender-scoped permission-rule list exists in saved configs."""
    if "permission_rules" in conf:
        return False
    conf["permission_rules"] = []
    return True


def migrate_config_dict(conf: dict) -> bool:
    """Bring a raw configuration document to the current revision.

    Args:
        conf: Mutable configuration loaded from disk.

    Returns:
        Whether the configuration changed.

    Raises:
        ConfigMigrationError: When ``schema_revision`` is newer than this build,
            because continuing would let integrity checking drop keys the writer
            did not understand.
    """
    revision = conf.get("schema_revision")
    # ``isinstance(True, int)`` is true, and a string or negative value is not a
    # revision; treat all of those as "no recorded revision" and migrate.
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        revision = 0

    if revision > CONFIG_SCHEMA_REVISION:
        raise ConfigMigrationError(
            f"configuration schema_revision {revision} is newer than this build's "
            f"{CONFIG_SCHEMA_REVISION}; upgrade the application or restore a backup",
        )

    changed = False
    while revision < CONFIG_SCHEMA_REVISION:
        if revision == 0:
            changed |= _migrate_flat_to_grouped(conf)
        elif revision == 1:
            changed |= _migrate_retired_gemini_embedding_model(conf)
        elif revision == 2:
            # Revision 3 unifies Local permission defaults for fresh installs,
            # but saved policies must not be rewritten: the legacy Windows
            # member default ("none") is indistinguishable from an explicit
            # opt-out, so preserve the document as written.
            pass
        elif revision == 3:
            changed |= _migrate_trace_storage(conf)
        elif revision == 4:
            changed |= _migrate_retired_computer_use_runtime(conf)
        elif revision == 5:
            changed |= _migrate_local_sandbox_policy(conf)
        elif revision == 6:
            changed |= _migrate_removed_qqofficial_use_markdown(conf)
        elif revision == 7:
            changed |= _migrate_removed_platform_logo_token(conf)
        elif revision == 8:
            changed |= _migrate_removed_runner_compression_options(conf)
        elif revision == 9:
            changed |= _migrate_removed_gemini_thinking_budget(conf)
        elif revision == 10:
            changed |= _migrate_dashboard_max_content_length_mb(conf)
        elif revision == 11:
            changed |= _migrate_prompt_cache_key_opt_in(conf)
        elif revision == 12:
            changed |= _migrate_tool_history_compress_defaults(conf)
        elif revision == 13:
            changed |= _migrate_night_compact_defaults(conf)
        elif revision == 14:
            changed |= _migrate_tool_search_defaults(conf)
        elif revision == 15:
            changed |= _migrate_add_permission_rules(conf)
        revision += 1
        changed = True

    conf["schema_revision"] = revision
    return changed


__all__ = [
    "CONFIG_SCHEMA_REVISION",
    "ConfigMigrationError",
    "migrate_config_dict",
]
