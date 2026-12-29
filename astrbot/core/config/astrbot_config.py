import asyncio
import copy
import enum
import hmac
import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass

from astrbot.core.config.agent_runner import normalize_agent_runner_for_load
from astrbot.core.config.migrations import migrate_config_dict
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.core.utils.auth_password import (
    generate_dashboard_password,
    hash_dashboard_password,
    is_pbkdf2_dashboard_password,
    validate_dashboard_password,
)

from .default import DEFAULT_CONFIG, DEFAULT_VALUE_MAP

ASTRBOT_CONFIG_PATH = os.path.join(get_astrbot_data_path(), "cmd_config.json")
DASHBOARD_INITIAL_PASSWORD_ENV = "ASTRBOT_DASHBOARD_INITIAL_PASSWORD"  # noqa: S105  # constant/name, not a credential
DASHBOARD_RESET_PASSWORD_ENV = "ASTRBOT_RESET_DASHBOARD_PASSWORD"  # noqa: S105  # constant/name, not a credential
logger = logging.getLogger("astrbot")


class RateLimitStrategy(enum.Enum):
    STALL = "stall"
    DISCARD = "discard"


class ConfigRevisionConflict(Exception):
    """The editing client read an older version of this configuration."""


@dataclass(frozen=True)
class _PendingConfigSave:
    """Metadata for one prepared write until it commits or is discarded."""

    changed_keys: frozenset[str] = frozenset()
    expected_revision: str | None = None
    managed_fields: frozenset[str] = frozenset()


def _config_values_equal(left: object, right: object) -> bool:
    """Compare persisted JSON values without treating bools as integers."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        if left.keys() != right.keys():
            return False
        return all(_config_values_equal(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _config_values_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


class AstrBotConfig(dict):
    """从配置文件中加载的配置，支持直接通过点号操作符访问根配置项。

    - 初始化时会将传入的 default_config 与配置文件进行比对，如果配置文件中缺少配置项则会自动插入默认值并进行一次写入操作。会递归检查配置项。
    - 如果配置文件路径对应的文件不存在，则会自动创建并写入默认配置。
    - 如果传入了 schema，将会通过 schema 解析出 default_config，此时传入的 default_config 会被忽略。
    """

    config_path: str
    default_config: dict
    schema: dict | None
    _save_state_lock: threading.Lock
    _save_commit_lock: threading.Lock
    _save_revision: int
    _save_committed_revision: int
    _committed_config: dict
    _key_versions: dict[str, int]
    _pending_saves: dict[int, _PendingConfigSave]
    _pending_conditional_revisions: set[str]
    _revision_key: bytes

    def __init__(
        self,
        config_path: str = ASTRBOT_CONFIG_PATH,
        default_config: dict = DEFAULT_CONFIG,
        schema: dict | None = None,
    ) -> None:
        super().__init__()

        # 调用父类的 __setattr__ 方法，防止保存配置时将此属性写入配置文件
        object.__setattr__(self, "config_path", config_path)
        object.__setattr__(self, "schema", schema)
        object.__setattr__(self, "_save_state_lock", threading.Lock())
        object.__setattr__(self, "_save_commit_lock", threading.Lock())
        object.__setattr__(self, "_save_revision", 0)
        object.__setattr__(self, "_save_committed_revision", 0)
        object.__setattr__(self, "_committed_config", {})
        object.__setattr__(self, "_key_versions", {})
        object.__setattr__(self, "_pending_saves", {})
        object.__setattr__(self, "_pending_conditional_revisions", set())
        object.__setattr__(self, "_revision_key", os.urandom(32))

        default_config = self._resolve_default_config(default_config, schema)
        object.__setattr__(self, "default_config", default_config)
        self._ensure_config_file(default_config)
        conf = self._load_config_dict(config_path)
        object.__setattr__(self, "_committed_config", copy.deepcopy(conf))
        dashboard_conf = conf.get("dashboard")
        stored_dashboard_password_change_required = bool(
            isinstance(dashboard_conf, dict)
            and dashboard_conf.get("password_change_required", False)
        )
        if stored_dashboard_password_change_required:
            object.__setattr__(
                self,
                "_dashboard_password_change_required_from_config",
                True,
            )
        # 检查配置完整性，并插入
        has_new = False
        if default_config is DEFAULT_CONFIG:
            has_new |= migrate_config_dict(conf)
            normalized_runner = normalize_agent_runner_for_load(
                conf.get("agent_runner")
            )
            if conf.get("agent_runner") != normalized_runner:
                conf["agent_runner"] = normalized_runner
                has_new = True
        has_new |= self.check_config_integrity(default_config, conf, schema=schema)
        if self._should_reset_dashboard_password(conf):
            self._reset_generated_dashboard_password(conf)
            has_new = True
        self.update(conf)
        if has_new:
            self.save_config()

        self.update(conf)

    def _resolve_default_config(
        self, default_config: dict, schema: dict | None
    ) -> dict:
        if schema is not None:
            return self._config_schema_to_default_config(schema)
        return default_config

    def _ensure_config_file(self, default_config: dict) -> None:
        if self.check_exist():
            return
        self.update(copy.deepcopy(default_config))
        self.save_config(indent=4)
        object.__setattr__(self, "first_deploy", True)

    @staticmethod
    def _load_config_dict(config_path: str) -> dict:
        with open(config_path, encoding="utf-8-sig") as f:
            conf_str = f.read()
        if conf_str.startswith("\ufeff"):
            conf_str = conf_str[1:]
        return json.loads(conf_str)

    def _should_reset_dashboard_password(self, conf: dict) -> bool:
        dashboard_conf = conf.get("dashboard")
        if not isinstance(dashboard_conf, dict):
            return False
        if self._consume_reset_dashboard_password_flag():
            return True
        # Legacy plaintext-free MD5 values no longer count as a usable password;
        # rotate to a generated PBKDF2 password so the old format can be removed.
        return not is_pbkdf2_dashboard_password(
            dashboard_conf.get("pbkdf2_password", "")
        )

    def _reset_generated_dashboard_password(self, conf: dict) -> None:
        generated_password = self._resolve_initial_dashboard_password()
        conf["dashboard"]["pbkdf2_password"] = hash_dashboard_password(
            generated_password
        )
        conf["dashboard"]["password"] = ""
        conf["dashboard"]["password_storage_upgraded"] = True
        conf["dashboard"]["password_change_required"] = True
        object.__setattr__(
            self,
            "_generated_dashboard_password",
            generated_password,
        )
        object.__setattr__(
            self,
            "_generated_dashboard_password_change_required",
            True,
        )

    @staticmethod
    def _consume_reset_dashboard_password_flag() -> bool:
        raw_value = os.environ.pop(DASHBOARD_RESET_PASSWORD_ENV, "")
        return raw_value.strip().lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def _resolve_initial_dashboard_password() -> str:
        env_password = os.environ.get(DASHBOARD_INITIAL_PASSWORD_ENV)
        if env_password is None:
            return generate_dashboard_password()
        validate_dashboard_password(env_password)
        return env_password

    def _config_schema_to_default_config(self, schema: dict) -> dict:
        """将 Schema 转换成 Config"""
        conf = {}

        def _parse_schema(schema: dict, conf: dict) -> None:
            for k, v in schema.items():
                if v["type"] not in DEFAULT_VALUE_MAP:
                    raise TypeError(
                        f"不受支持的配置类型 {v['type']}。支持的类型有：{DEFAULT_VALUE_MAP.keys()}",
                    )
                if "default" in v:
                    default = v["default"]
                else:
                    default = DEFAULT_VALUE_MAP[v["type"]]

                if v["type"] == "object":
                    conf[k] = {}
                    _parse_schema(v["items"], conf[k])
                elif v["type"] == "template_list":
                    conf[k] = copy.deepcopy(default)
                else:
                    conf[k] = copy.deepcopy(default)

        _parse_schema(schema, conf)

        return conf

    def check_config_integrity(
        self,
        refer_conf: dict,
        conf: dict,
        path="",
        schema: dict | None = None,
    ):
        """Check the integrity of a user config against its reference defaults.

        Args:
            refer_conf: Reference configuration holding default values.
            conf: User configuration, checked and normalized in place.
            path: Dot-separated path of the current level, used for logging.
            schema: Schema nodes parallel to ``refer_conf`` at this level. Entries
                declared as ``"type": "dict"`` are free-form mappings, so their
                user-added keys are preserved instead of being treated as stale.

        Returns:
            True if any items were added or the key order was fixed.
        """
        has_new = False

        # 创建一个新的有序字典以保持参考配置的顺序
        new_conf = {}

        has_new |= self._sync_config_against_reference(
            refer_conf=refer_conf,
            conf=conf,
            new_conf=new_conf,
            path=path,
            schema=schema,
        )
        has_new |= self._remove_unknown_config_keys(
            refer_conf=refer_conf,
            conf=conf,
            path=path,
        )
        has_new |= self._fix_config_key_order(conf=conf, new_conf=new_conf, path=path)

        # 更新原始配置
        conf.clear()
        conf.update(new_conf)

        return has_new

    def _sync_config_against_reference(
        self,
        *,
        refer_conf: dict,
        conf: dict,
        new_conf: dict,
        path: str,
        schema: dict | None = None,
    ) -> bool:
        has_new = False
        for key, value in refer_conf.items():
            current_path = path + "." + key if path else key
            child_schema = schema.get(key) if isinstance(schema, dict) else None
            if key not in conf:
                logger.info("Config key missing; added default.")
                new_conf[key] = copy.deepcopy(value)
                has_new = True
                continue
            if conf[key] is None:
                new_conf[key] = copy.deepcopy(value)
                has_new = True
                continue
            if not isinstance(value, dict):
                new_conf[key] = conf[key]
                continue
            if not isinstance(conf[key], dict):
                new_conf[key] = copy.deepcopy(value)
                has_new = True
                continue
            if current_path == "agent_runner.config":
                # Runner config is normalized according to runner_type when saved.
                new_conf[key] = conf[key]
                continue
            if isinstance(child_schema, dict) and child_schema.get("type") == "dict":
                # Free-form mapping declared as "type": "dict": user-added
                # keys are data instead of stale entries, keep them as-is.
                new_conf[key] = conf[key]
                continue
            child_items = (
                child_schema.get("items") if isinstance(child_schema, dict) else None
            )
            child_has_new = self.check_config_integrity(
                value,
                conf[key],
                current_path,
                schema=child_items if isinstance(child_items, dict) else None,
            )
            new_conf[key] = conf[key]
            has_new |= child_has_new
        return has_new

    @staticmethod
    def _strip_unknown_config_keys(
        refer_conf: dict,
        conf: dict,
        *,
        path: str = "",
        schema: dict | None = None,
    ) -> None:
        """Remove keys from ``conf`` that are absent from ``refer_conf``.

        Recurses into matching dict values. Leaves ``agent_runner.config``
        and schema ``"type": "dict"`` mappings intact, matching load-time
        integrity. An empty ``refer_conf`` is a no-op so fixtures with
        ``default_config={}`` are not wiped.
        """
        if not refer_conf:
            return
        for key in list(conf.keys()):
            current_path = f"{path}.{key}" if path else key
            if key not in refer_conf:
                del conf[key]
                continue
            if current_path == "agent_runner.config":
                continue
            child_schema = schema.get(key) if isinstance(schema, dict) else None
            if isinstance(child_schema, dict) and child_schema.get("type") == "dict":
                continue
            if isinstance(refer_conf[key], dict) and isinstance(conf[key], dict):
                child_items = (
                    child_schema.get("items")
                    if isinstance(child_schema, dict)
                    else None
                )
                AstrBotConfig._strip_unknown_config_keys(
                    refer_conf[key],
                    conf[key],
                    path=current_path,
                    schema=child_items if isinstance(child_items, dict) else None,
                )

    def _remove_unknown_config_keys(
        self,
        *,
        refer_conf: dict,
        conf: dict,
        path: str,
    ) -> bool:
        has_new = False
        for key in list(conf.keys()):
            if key in refer_conf:
                continue
            current_path = path + "." + key if path else key
            logger.info("Config key removed: %s", current_path)
            has_new = True
        return has_new

    def _fix_config_key_order(self, *, conf: dict, new_conf: dict, path: str) -> bool:
        if list(conf.keys()) == list(new_conf.keys()):
            return False
        if path:
            logger.info("Config key order fixed: %s", path)
        else:
            logger.info("Config key order fixed")
        return True

    def save_config(
        self, replace_config: dict | None = None, *, indent: int = 2
    ) -> None:
        """Persist the current configuration synchronously.

        Args:
            replace_config: Values to merge into the configuration before saving.
            indent: Number of spaces used to indent the JSON output.
        """
        snapshot, revision = self._prepare_config_snapshot(replace_config)
        self._write_config_snapshot(snapshot, revision, indent)

    async def save_config_async(
        self,
        replace_config: dict | None = None,
        *,
        indent: int = 2,
        managed_fields: frozenset[str] = frozenset(),
    ) -> bool:
        """Persist a stable configuration snapshot without blocking the event loop.

        Args:
            replace_config: Values to merge into the configuration before saving.
            indent: Number of spaces used to indent the JSON output.
            managed_fields: Fields owned by another endpoint; a concurrent
                change to one is preserved rather than replaced from the
                incoming snapshot.

        Returns:
            Whether this snapshot replaced the persisted configuration.
        """
        snapshot, revision = self._prepare_config_snapshot(
            replace_config,
            managed_fields=managed_fields,
        )
        return await asyncio.to_thread(
            self._write_config_snapshot,
            snapshot,
            revision,
            indent,
        )

    def edit_snapshot(
        self, *, managed_fields: frozenset[str] = frozenset()
    ) -> tuple[dict, str]:
        """Read one snapshot and a version scoped to fields the editor owns."""
        with self._save_state_lock:
            snapshot = copy.deepcopy(dict(self))
            return snapshot, self._revision_tag(snapshot, managed_fields)

    def _revision_tag(self, config: dict, managed_fields: frozenset[str]) -> str:
        # Include unredacted editable values and a monotonic per-field counter
        # without exposing them to the client. The counter keeps a revert from
        # matching an older revision, while managed-field writes leave the
        # editor's own fields untouched. A new config object gets a fresh key,
        # invalidating pre-reload drafts.
        editable = {k: v for k, v in config.items() if k not in managed_fields}
        versions = {key: self._key_versions.get(key, 0) for key in editable}
        data = json.dumps(
            {"editable": editable, "versions": versions},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return hmac.digest(self._revision_key, data, "sha256").hex()

    async def save_config_revision(
        self,
        replace_config: dict | None,
        *,
        expected_revision: str,
        managed_fields: frozenset[str] = frozenset(),
        indent: int = 2,
    ) -> str | None:
        """Persist a conditional edit and return its version when durable."""
        snapshot, revision = self._prepare_config_snapshot(
            replace_config,
            expected_revision=expected_revision,
            managed_fields=managed_fields,
        )

        def persist() -> str | None:
            try:
                if not self._write_config_snapshot(snapshot, revision, indent):
                    return None
                with self._save_state_lock:
                    return self._revision_tag(self, managed_fields)
            finally:
                with self._save_state_lock:
                    self._pending_conditional_revisions.discard(expected_revision)

        try:
            return await asyncio.to_thread(persist)
        except BaseException:
            with self._save_state_lock:
                self._pending_conditional_revisions.discard(expected_revision)
            raise

    def _prepare_config_snapshot(
        self,
        replace_config: dict | None,
        *,
        expected_revision: str | None = None,
        managed_fields: frozenset[str] = frozenset(),
    ) -> tuple[dict, int]:
        """Create an isolated snapshot and allocate its save revision."""
        with self._save_state_lock:
            if expected_revision is not None:
                if (
                    expected_revision in self._pending_conditional_revisions
                    or expected_revision != self._revision_tag(self, managed_fields)
                ):
                    raise ConfigRevisionConflict
            snapshot = copy.deepcopy(dict(self))
            changed_keys: set[str] = set()
            if replace_config:
                incoming = copy.deepcopy(dict(replace_config))
                # Managed values can change while the editor awaits validation.
                for key in managed_fields:
                    incoming.pop(key, None)
                self._strip_unknown_config_keys(
                    self.default_config,
                    incoming,
                    schema=self.schema,
                )
                for key, value in incoming.items():
                    if key not in snapshot or not _config_values_equal(
                        snapshot[key], value
                    ):
                        changed_keys.add(key)
                    snapshot[key] = value
            revision = self._save_revision + 1
            object.__setattr__(self, "_save_revision", revision)
            self._pending_saves[revision] = _PendingConfigSave(
                changed_keys=frozenset(changed_keys),
                expected_revision=expected_revision,
                managed_fields=managed_fields,
            )
            if expected_revision is not None:
                self._pending_conditional_revisions.add(expected_revision)
        return snapshot, revision

    def _matches_expected_revision(self, pending: _PendingConfigSave) -> bool:
        """Compare the live editable state with the pending conditional base."""
        return pending.expected_revision == self._revision_tag(
            self, pending.managed_fields
        )

    def _write_config_snapshot(
        self,
        snapshot: dict,
        revision: int,
        indent: int,
    ) -> bool:
        """Write a prepared snapshot unless a newer one was already committed."""
        with self._save_state_lock:
            pending = self._pending_saves.pop(revision, _PendingConfigSave())
        temp_path: str | None = None
        committed = False
        try:
            temp_path = self._write_temp_snapshot(snapshot, indent)
            with self._save_commit_lock:
                if pending.expected_revision is not None:
                    with self._save_state_lock:
                        if not self._matches_expected_revision(pending):
                            return False
                if revision > self._save_committed_revision:
                    self._commit_snapshot_locked(
                        temp_path,
                        snapshot,
                        revision,
                        pending.changed_keys,
                    )
                    committed = True
                    return True
                if pending.expected_revision is None:
                    return False
                # A managed-only background write overtook this conditional
                # edit. Commit it only while the editable state still matches
                # the revision the client read, keeping the latest managed
                # fields from the live configuration.
                with self._save_state_lock:
                    if not self._matches_expected_revision(pending):
                        return False
                    retry_snapshot = copy.deepcopy(snapshot)
                    committed = self._committed_config
                    for key in pending.managed_fields:
                        if key in committed:
                            retry_snapshot[key] = copy.deepcopy(committed[key])
                        else:
                            retry_snapshot.pop(key, None)
                    retry_revision = (
                        max(self._save_revision, self._save_committed_revision) + 1
                    )
                    object.__setattr__(self, "_save_revision", retry_revision)
                self._overwrite_temp_snapshot(temp_path, retry_snapshot, indent)
                self._commit_snapshot_locked(
                    temp_path,
                    retry_snapshot,
                    retry_revision,
                    pending.changed_keys,
                )
                committed = True
                return True
        finally:
            if not committed and temp_path is not None:
                try:
                    os.unlink(temp_path)
                except FileNotFoundError:
                    # The temp snapshot is already gone on this path.
                    pass

    def _write_temp_snapshot(self, snapshot: dict, indent: int) -> str:
        directory = os.path.dirname(os.path.abspath(self.config_path)) or "."
        os.makedirs(directory, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(
            dir=directory,
            prefix=f".{os.path.basename(self.config_path)}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8-sig") as f:
                self._dump_snapshot(f, snapshot, indent)
        except BaseException:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                # The temp snapshot was already removed on the failure path.
                pass
            raise
        return temp_path

    @staticmethod
    def _dump_snapshot(file_obj, snapshot: dict, indent: int) -> None:
        json.dump(snapshot, file_obj, indent=indent, ensure_ascii=False)
        file_obj.flush()
        os.fsync(file_obj.fileno())

    def _overwrite_temp_snapshot(
        self, temp_path: str, snapshot: dict, indent: int
    ) -> None:
        with open(temp_path, "w", encoding="utf-8-sig") as f:
            self._dump_snapshot(f, snapshot, indent)

    def _commit_snapshot_locked(
        self,
        temp_path: str,
        snapshot: dict,
        revision: int,
        changed_keys: frozenset[str],
    ) -> None:
        """Replace the config file and publish the committed state atomically."""
        os.replace(temp_path, self.config_path)
        with self._save_state_lock:
            previous = self._committed_config
            for key in set(previous) | set(snapshot):
                if (
                    key not in previous
                    or key not in snapshot
                    or not _config_values_equal(previous[key], snapshot[key])
                ):
                    self._key_versions[key] = self._key_versions.get(key, 0) + 1
            object.__setattr__(self, "_committed_config", copy.deepcopy(snapshot))
            for key in changed_keys:
                if key in snapshot:
                    self[key] = copy.deepcopy(snapshot[key])
                else:
                    self.pop(key, None)
            object.__setattr__(self, "_save_committed_revision", revision)

    def __getattr__(self, item):
        try:
            return self[item]
        except KeyError:
            return None

    def __delattr__(self, key) -> None:
        try:
            del self[key]
            self.save_config()
        except KeyError:
            raise AttributeError(f"没有找到 Key: '{key}'")

    def __setattr__(self, key, value) -> None:
        self[key] = value

    def check_exist(self) -> bool:
        if not self.config_path:  # 加判空
            return False
        return os.path.exists(self.config_path)
