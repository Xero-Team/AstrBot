"""Provider presets the operator switches a coding CLI between.

Switching a preset in ``btw.cli_providers`` updates the CLI's global settings.
A delegated run can add its own agent-specific provider layer. Runs without
one can pick up the same defaults as an interactive session.

* Claude Code keeps everything in ``~/.claude/settings.json``, and merges the
  ``env`` block over the process environment.  It is JSON, so it is parsed,
  merged key by key, and written back with every other key preserved.
* Codex keeps ``~/.codex/config.toml`` and ``~/.codex/auth.json``.  The standard
  library reads TOML but cannot write it, and rewriting a file we cannot parse
  faithfully would drop the user's comments, so AstrBot's keys are written as a
  comment-delimited section instead. This keeps the top-level keys above the
  tables and preserves unrelated settings and comments.

The first write records the original file or its absence. Replacements are
atomic, and a file holding a credential is restricted to its owner.
"""

import hashlib
import json
import os
import re
import tempfile
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from filelock import FileLock, Timeout

CODING_GLOBAL_AGENT_TYPES = ("claude_code", "codex")

# What AstrBot writes into a file it does not own.
CLAUDE_SETTINGS_FILE = "settings.json"
CODEX_CONFIG_FILE = "config.toml"
CODEX_AUTH_FILE = "auth.json"
CODEX_PROVIDER_ID = "astrbot_btw"
CODEX_MANAGED_BEGIN = "# >>> astrbot btw (managed; do not edit between these lines)"
CODEX_MANAGED_END = "# <<< astrbot btw"
# Every credential AstrBot stores in ``auth.json`` is named with this prefix.
_CODEX_KEY_PREFIX = "ASTRBOT_BTW_CODEX_KEY_"
# The keys AstrBot owns in Claude Code's ``env`` block.
_CLAUDE_MANAGED_KEYS = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_AUTH_TOKEN",
)

# A one-time copy of the file as it was before AstrBot first wrote to it.
BACKUP_SUFFIX = ".astrbot-backup"
# An absent original must stay distinguishable from a real empty file.
CREATED_SUFFIX = ".astrbot-created"
# A file holding a credential is readable by its owner and nobody else.
PRIVATE_FILE_MODE = 0o600
# Concurrent switches of the same CLI file wait this long for the other worker.
LOCK_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class ManagedFile:
    """One file AstrBot writes into, and what it currently holds."""

    path: Path
    exists: bool
    managed: bool
    # What AstrBot last wrote, as far as it can be read back.  A credential is
    # reported as present, never as its value.
    base_url: str
    model: str
    has_credential: bool
    backed_up: bool


def claude_home() -> Path:
    """Return the Claude Code configuration directory."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured) if configured else Path.home() / ".claude"


def codex_home() -> Path:
    """Return the Codex configuration directory."""
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def target_path(cli: str) -> Path:
    """Return the file a provider for ``cli`` is written into."""
    if cli == "claude_code":
        return claude_home() / CLAUDE_SETTINGS_FILE
    if cli == "codex":
        return codex_home() / CODEX_CONFIG_FILE
    raise ValueError(f"Unknown coding agent type: {cli!r}")


def provider_slug(provider_id: object) -> str:
    """Return the filesystem-safe form of a provider id."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(provider_id or "provider")).strip("-.")
    return safe[:64] or "provider"


def credential_env_name(provider_id: object) -> str:
    """Return the variable a Codex provider's section reads its key from."""
    return f"{_CODEX_KEY_PREFIX}{provider_slug(provider_id).upper().replace('-', '_')}"


# ── the provider list ────────────────────────────────────────────────────────


def _text(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def normalize_cli_providers(raw: object) -> list[dict]:
    """Return the usable provider entries of a profile, in order.

    A malformed entry is dropped rather than raised: the list comes from a
    profile, and one bad entry must not stop the others from being usable.
    """
    providers: list[dict] = []
    seen: set[str] = set()
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, Mapping):
            continue
        provider_id = _text(entry.get("id")).strip()
        if not provider_id or provider_id in seen:
            continue
        seen.add(provider_id)
        providers.append(
            {
                "id": provider_id,
                "name": _text(entry.get("name"), provider_id).strip() or provider_id,
                "cli": _text(entry.get("cli")).strip(),
                "base_url": _text(entry.get("base_url")).strip(),
                "api_key": _text(entry.get("api_key")).strip(),
                "model": _text(entry.get("model")).strip(),
                "note": _text(entry.get("note")).strip(),
            }
        )
    return providers


def providers_for_cli(raw: object, cli: str) -> list[dict]:
    """Return the entries that apply to one CLI, and the ones for both.

    An entry with no ``cli`` applies to every CLI AstrBot knows how to write,
    which is what an operator means when they do not pick one.
    """
    return [
        provider
        for provider in normalize_cli_providers(raw)
        if not provider["cli"] or provider["cli"] == cli
    ]


def select_provider(raw: object, provider_id: str) -> dict | None:
    """Return the named provider, or ``None`` when the list has no such id."""
    wanted = provider_id.strip()
    if not wanted:
        return None
    for provider in normalize_cli_providers(raw):
        if provider["id"] == wanted:
            return provider
    return None


# ── reading and writing the CLI's own files ──────────────────────────────────


def _backup_path(path: Path) -> Path:
    return path.with_name(path.name + BACKUP_SUFFIX)


def _created_path(path: Path) -> Path:
    return path.with_name(path.name + CREATED_SUFFIX)


def _lock_path(path: Path) -> Path:
    """Return a deterministic lock path for one CLI target file."""
    root = Path(tempfile.gettempdir()) / ".astrbot" / "btw-cli-locks"
    normalized = os.path.normcase(str(path.expanduser().resolve()))
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return root / f"{digest}.lock"


@contextmanager
def _target_lock(path: Path) -> Iterator[None]:
    """Serialize switches and take-backs that target the same CLI file.

    The lock lives outside the user's CLI directory and is keyed by the resolved
    target path, so separate AstrBot processes and roots share it.
    """
    lock_path = _lock_path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(
        lock_path,
        timeout=LOCK_TIMEOUT_SECONDS,
        fallback_to_soft=False,
        preserve_lock_file=True,
    )
    try:
        lock.acquire()
    except Timeout as exc:
        raise OSError(
            f"Timed out waiting for another process to finish updating {path}."
        ) from exc
    try:
        yield
    finally:
        lock.release()


def _read_json(path: Path) -> dict:
    """Return a JSON object from ``path``, or an empty one.

    For a reader, a file that cannot be parsed is absent: there is nothing to
    report about it and nothing to change.  A caller that is about to write
    wants :func:`_read_json_object` instead -- for it the same fallback would
    mean replacing the file, and the operator's own configuration is not this
    module's to discard.
    """
    try:
        return _read_json_object(path)
    except ValueError:
        return {}


def _read_json_object(path: Path) -> dict:
    """Return ``path`` as a JSON object, or an empty object when it is absent.

    A file that exists and cannot be read as a JSON object is an error rather
    than an absence, because a write has nowhere to put the difference: it would
    replace settings that are not ours with the handful of keys we do own.
    """
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"{path} is not valid JSON. AstrBot will not replace it; fix or move "
            f"it before switching a provider."
        ) from exc
    if not isinstance(payload, dict):
        raise ValueError(
            f"{path} does not hold a JSON object. AstrBot will not replace it; "
            f"fix or move it before switching a provider."
        )
    return payload


def _atomic_write(
    path: Path,
    text: str,
    *,
    private: bool,
    replaced: list[bool] | None = None,
) -> None:
    """Replace ``path`` so a reader never sees a partial file.

    ``replaced`` records that ``os.replace`` already landed when a later step
    raises, so a caller can keep the marker of a file it created.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".astrbot-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if private:
            os.chmod(temporary, PRIVATE_FILE_MODE)
        os.replace(temporary, path)
        temporary = None
        if replaced is not None:
            replaced.append(True)
        _fsync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _fsync_directory(directory: Path) -> None:
    """Flush a directory entry, where the platform lets us open one.

    Best effort by design: neither step is what makes the write correct, and a
    platform that refuses either one still has the rename, which is the part
    that matters.
    """
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        # Windows cannot open a directory this way.
        return
    try:
        os.fsync(descriptor)
    except OSError:
        # A filesystem that does not support it; the rename already landed.
        pass
    finally:
        os.close(descriptor)


def _write_managed_file(
    path: Path,
    text: str,
    *,
    private: bool,
    backup: bool = True,
    managed_only: bool = False,
    original_text: str | None = None,
) -> None:
    """Remember the original file or its absence across provider switches.

    ``backup=False`` is for a file whose user content survives individual key
    edits (Codex's ``auth.json``): only its absence is recorded, so a credential
    the user already had is never copied into a second file.  ``managed_only``
    and ``original_text`` describe a file an earlier version wrote itself: it
    held nothing but AstrBot's output, or its pre-AstrBot content is the file
    without that output.
    """
    backup_path = _backup_path(path)
    created = _created_path(path)
    first_write = not created.exists() and (not backup or not backup_path.exists())
    recorded_created = False
    if first_write:
        if not path.is_file():
            _atomic_write(created, "", private=True)
            recorded_created = True
        elif managed_only:
            _atomic_write(created, "", private=True)
            recorded_created = True
        elif backup:
            original = (
                original_text
                if original_text is not None
                else path.read_text(encoding="utf-8", newline="")
            )
            _atomic_write(backup_path, original, private=True)
    replaced: list[bool] = []
    try:
        _atomic_write(path, text, private=private, replaced=replaced)
    except OSError:
        if recorded_created and not replaced:
            created.unlink(missing_ok=True)
        raise


@dataclass(frozen=True, slots=True)
class _FileSnapshot:
    path: Path
    text: str | None
    private: bool


def _capture_files(entries: tuple[tuple[Path, bool], ...]) -> list[_FileSnapshot]:
    """Remember the current contents or absence of each file in ``entries``."""
    snapshots: list[_FileSnapshot] = []
    for path, private in entries:
        text = path.read_text(encoding="utf-8", newline="") if path.is_file() else None
        snapshots.append(_FileSnapshot(path=path, text=text, private=private))
    return snapshots


def _restore_files(snapshots: list[_FileSnapshot]) -> None:
    """Put every file back to the state its snapshot recorded."""
    for snapshot in snapshots:
        if snapshot.text is None:
            snapshot.path.unlink(missing_ok=True)
            continue
        current = (
            snapshot.path.read_text(encoding="utf-8", newline="")
            if snapshot.path.is_file()
            else None
        )
        if current != snapshot.text:
            _atomic_write(snapshot.path, snapshot.text, private=snapshot.private)


@contextmanager
def _rollback_files(entries: tuple[tuple[Path, bool], ...]) -> Iterator[None]:
    """Restore each file in ``entries`` when the guarded operation fails."""
    snapshots = _capture_files(entries)
    try:
        yield
    except BaseException as exc:
        try:
            _restore_files(snapshots)
        except OSError as rollback_error:
            exc.add_note(f"Could not restore the previous CLI files: {rollback_error}")
        raise


def write_generated_layer(path: Path, text: str) -> None:
    """Reuse identical layers. Concurrent creators have separate temporary files."""
    if path.is_file():
        expected = text.encode("utf-8")
        with path.open("rb") as current:
            if current.read(len(expected) + 1) == expected:
                return
    _atomic_write(path, text, private=False)


def codex_provider_toml(
    base_url: str,
    model: str,
    env_key: str,
    *,
    name: str = "AstrBot",
    wire_api: str = "responses",
) -> str:
    """Render the same TOML strings in global presets and delegated profiles."""

    def quote(value: str) -> str:
        # TOML rejects JSON's surrogate-pair escapes for non-BMP characters
        # and literal DEL, but accepts the other JSON basic-string escapes.
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")

    lines = [f"model_provider = {quote(CODEX_PROVIDER_ID)}"]
    if model:
        lines.append(f"model = {quote(model)}")
    lines.append("")
    lines.append(f"[model_providers.{CODEX_PROVIDER_ID}]")
    lines.append(f"name = {quote(name)}")
    lines.append(f"base_url = {quote(base_url)}")
    if env_key:
        lines.append(f"env_key = {quote(env_key)}")
    lines.append(f"wire_api = {quote(wire_api)}")
    return "\n".join(lines)


def _split_at_first_table(text: str) -> tuple[str, str]:
    """Split text before its first table so top-level keys stay top-level."""
    lines = text.splitlines(keepends=True)
    prefix = ""
    for index, line in enumerate(lines):
        if line.lstrip().startswith("["):
            try:
                tomllib.loads(prefix)
            except tomllib.TOMLDecodeError:
                # A bracket inside a multi-line array or string is not a table.
                pass
            else:
                head = prefix.strip("\n")
                tail = "".join(lines[index:]).strip("\n")
                return head, tail
        prefix += line
    return text.strip("\n"), ""


def _strip_top_level_keys(text: str, keys: set[str]) -> str:
    """Remove complete assignments, including quoted keys and multiline values.

    A dotted or inline table that merely starts with a managed key is kept:
    the statement also carries nested user settings, so the candidate parse
    reports the conflict instead of this function dropping them.
    """
    lines: list[str] = []
    statement = ""
    for line in text.splitlines(keepends=True):
        statement += line
        try:
            parsed = tomllib.loads(statement)
        except tomllib.TOMLDecodeError:
            # The entire file was parsed first. This value spans more lines.
            continue
        conflicts = keys & parsed.keys()
        if not conflicts or any(isinstance(parsed[key], Mapping) for key in conflicts):
            lines.append(statement)
        statement = ""
    if statement:
        raise ValueError("Could not preserve a complete TOML assignment.")
    return "".join(lines)


def _managed_bounds(text: str) -> tuple[int, int] | None:
    """Return where AstrBot's section starts and ends past the end marker."""
    start = text.find(CODEX_MANAGED_BEGIN)
    if start == -1:
        return None
    end = text.find(CODEX_MANAGED_END, start)
    if end == -1:
        return None
    return start, end + len(CODEX_MANAGED_END)


def _has_unclosed_block(text: str) -> bool:
    """Whether an opening marker is left without its closing one.

    That happens when the file was edited by hand or truncated, and where the
    section was meant to stop is not knowable from what is left.  Both reading
    and writing refuse it rather than guess: a write that guessed would add a
    second section in front of the orphan and then, next time, strip only its
    own, leaving the file growing a block at a time.
    """
    start = text.find(CODEX_MANAGED_BEGIN)
    return start != -1 and text.find(CODEX_MANAGED_END, start) == -1


def _strip_managed_block(text: str) -> str:
    """Return ``text`` without AstrBot's section, keeping everything else."""
    bounds = _managed_bounds(text)
    if bounds is None:
        return text
    start, end = bounds
    while end < len(text) and text[end] == "\n":
        end += 1
    return text[:start] + text[end:]


def _claude_managed(path: Path, env: Mapping) -> bool:
    """Whether AstrBot has settings in a Claude file rather than the user's own.

    A created marker or backup is affirmative evidence that AstrBot wrote the
    file, so a remaining model or credential is still ours even after the
    endpoint is removed.  Legacy files without evidence count only through
    ``ANTHROPIC_BASE_URL``; a model alone can be the operator's own selection.
    """
    return (
        _created_path(path).is_file()
        or _backup_path(path).is_file()
        or "ANTHROPIC_BASE_URL" in env
    )


def read_state(cli: str) -> ManagedFile:
    """Report what the CLI's global config currently holds.

    Never returns a credential, only whether one is present.
    """
    path = target_path(cli)
    if cli == "claude_code":
        payload = _read_json(path)
        env = payload.get("env")
        env = env if isinstance(env, Mapping) else {}
        return ManagedFile(
            path=path,
            exists=path.is_file(),
            managed=_claude_managed(path, env),
            base_url=str(env.get("ANTHROPIC_BASE_URL", "") or ""),
            model=str(env.get("ANTHROPIC_MODEL", "") or ""),
            has_credential=bool(env.get("ANTHROPIC_AUTH_TOKEN")),
            backed_up=_backup_path(path).is_file(),
        )

    text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    base_url = ""
    model = ""
    env_key = ""
    bounds = _managed_bounds(text)
    if bounds is not None:
        try:
            config = tomllib.loads(text[bounds[0] : bounds[1]])
        except tomllib.TOMLDecodeError:
            config = {}
        model = _text(config.get("model"))
        providers = config.get("model_providers")
        if isinstance(providers, Mapping):
            provider = providers.get(CODEX_PROVIDER_ID)
            if isinstance(provider, Mapping):
                base_url = _text(provider.get("base_url"))
                env_key = _text(provider.get("env_key"))
    auth = _read_json(codex_home() / CODEX_AUTH_FILE)
    return ManagedFile(
        path=path,
        exists=path.is_file(),
        managed=bounds is not None,
        base_url=base_url,
        model=model,
        has_credential=bool(auth.get(env_key)) if env_key else False,
        backed_up=_backup_path(path).is_file(),
    )


def apply_provider(cli: str, provider: Mapping) -> ManagedFile:
    """Make one provider the CLI's default on this host.

    Args:
        cli: ``claude_code`` or ``codex``.
        provider: A normalized provider entry.

    Returns:
        The state the target file is in after the write.
    """
    if cli not in CODING_GLOBAL_AGENT_TYPES:
        raise ValueError(f"Unknown coding agent type: {cli!r}")
    provider_id = _text(provider.get("id")).strip()
    base_url = _text(provider.get("base_url")).strip()
    model = _text(provider.get("model")).strip()
    api_key = _text(provider.get("api_key")).strip()
    if not provider_id:
        raise ValueError("A provider needs an id before it can be applied.")
    if not base_url and not api_key:
        raise ValueError(
            "A provider needs an endpoint or a key before it can be applied."
        )

    path = target_path(cli)
    with _target_lock(path):
        if cli == "claude_code":
            return _apply_claude_provider(
                path, base_url=base_url, model=model, api_key=api_key
            )
        return _apply_codex_provider(
            path,
            provider_id=provider_id,
            base_url=base_url,
            model=model,
            api_key=api_key,
        )


def _apply_claude_provider(
    path: Path, *, base_url: str, model: str, api_key: str
) -> ManagedFile:
    """Write one provider into Claude Code's settings, backing up the original."""
    # Read before backing up: a file that is refused needs no copy taken.
    # `_read_json_object` refuses a file that exists and is not a JSON
    # object, which is what keeps the fallback to `{}` from becoming a
    # replacement of everything in it.
    payload = _read_json_object(path)
    env = payload.get("env")
    env = dict(env) if isinstance(env, Mapping) else {}
    env["ANTHROPIC_BASE_URL"] = base_url
    if model:
        env["ANTHROPIC_MODEL"] = model
    else:
        env.pop("ANTHROPIC_MODEL", None)
    if api_key:
        env["ANTHROPIC_AUTH_TOKEN"] = api_key
    else:
        env.pop("ANTHROPIC_AUTH_TOKEN", None)
    payload["env"] = env
    with _rollback_files(
        (
            (path, bool(api_key)),
            (_backup_path(path), True),
            (_created_path(path), True),
        )
    ):
        _write_managed_file(
            path,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            private=bool(api_key),
        )
    return read_state("claude_code")


def _apply_codex_provider(
    path: Path,
    *,
    provider_id: str,
    base_url: str,
    model: str,
    api_key: str,
) -> ManagedFile:
    """Write one provider's config and credential together, or neither."""
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    if _has_unclosed_block(existing):
        raise ValueError(
            f"{path} opens AstrBot's section with {CODEX_MANAGED_BEGIN!r} and "
            f"never closes it, so where that section ends cannot be known. "
            f"Close or remove it before switching a provider."
        )
    # Both files are read before either is written, so a refusal here leaves the
    # CLI's configuration as it was rather than switched in part.
    auth_path = codex_home() / CODEX_AUTH_FILE
    _read_json_object(auth_path)
    tomllib.loads(existing)

    env_key = credential_env_name(provider_id)
    layer = codex_provider_toml(base_url, model, env_key if api_key else "")
    block = f"{CODEX_MANAGED_BEGIN}\n{layer}\n{CODEX_MANAGED_END}"
    existing_without_block = _strip_managed_block(existing)
    managed_only = (
        _managed_bounds(existing) is not None and not existing_without_block.strip()
    )
    rest_top_level, rest_tables = _split_at_first_table(existing_without_block)
    rest_top_level = _strip_top_level_keys(
        rest_top_level,
        {"model", "model_provider"},
    )
    # Keep the managed block contiguous: a later rewrite removes exactly this
    # range. User top-level keys stay above it and user tables below it so the
    # file remains valid TOML and unrelated configuration survives.
    parts = [
        part.strip("\n")
        for part in (rest_top_level, block, rest_tables)
        if part.strip()
    ]
    candidate = "\n\n".join(parts) + "\n"
    try:
        tomllib.loads(candidate)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            f"{path} has top-level settings that conflict with AstrBot's section: {exc}"
        ) from exc
    with _rollback_files(
        (
            (path, False),
            (_backup_path(path), True),
            (_created_path(path), True),
            (auth_path, True),
            (_created_path(auth_path), True),
        )
    ):
        # A file an earlier version created without markers holds only AstrBot's
        # section: that is the state to remember, not a backup of our own output.
        _write_managed_file(
            path,
            candidate,
            private=False,
            managed_only=managed_only,
            original_text=existing_without_block if _managed_bounds(existing) else None,
        )
        _apply_codex_credential(env_key, api_key)
    return read_state("codex")


def _apply_codex_credential(env_key: str, api_key: str) -> None:
    """Put one provider's key in ``auth.json``, or take it out.

    Only this provider's own variable is touched: switching to a provider that
    has no key must not delete the key a different provider stored.
    """
    auth_path = codex_home() / CODEX_AUTH_FILE
    if not api_key and not auth_path.is_file():
        return
    auth = _read_json_object(auth_path)
    if api_key:
        auth[env_key] = api_key
    else:
        auth.pop(env_key, None)
    _write_codex_auth(auth_path, auth)


def _write_codex_auth(auth_path: Path, auth: Mapping) -> None:
    """Persist ``auth.json`` without ever copying the user's file aside.

    The user's own keys survive every write, so the only state worth recording
    is whether the file was absent: when AstrBot's keys were the whole file,
    taking them back removes it instead of leaving an empty object behind.
    """
    created = _created_path(auth_path)
    if not auth and created.is_file():
        auth_path.unlink(missing_ok=True)
        created.unlink(missing_ok=True)
        return
    if not auth and not auth_path.is_file():
        return
    _write_managed_file(
        auth_path,
        json.dumps(auth, ensure_ascii=False, indent=2) + "\n",
        private=True,
        backup=False,
    )


def remove_provider(cli: str, provider_id: str = "") -> ManagedFile:
    """Take AstrBot's configuration back out, leaving the user's own.

    Restores the pre-AstrBot file when there is a backup, because that is the
    only record of what the user had before; otherwise it removes just the keys
    AstrBot wrote.  A provider id drops that provider's stored credential too.
    """
    if cli not in CODING_GLOBAL_AGENT_TYPES:
        raise ValueError(f"Unknown coding agent type: {cli!r}")
    path = target_path(cli)
    with _target_lock(path):
        return _remove_provider_locked(cli, provider_id, path)


def _codex_entries(path: Path) -> tuple[tuple[Path, bool], ...]:
    """Return the config and credential files one Codex operation may change."""
    auth_path = codex_home() / CODEX_AUTH_FILE
    return (
        (path, False),
        (_backup_path(path), True),
        (_created_path(path), True),
        (auth_path, True),
        (_created_path(auth_path), True),
    )


def _remove_provider_locked(cli: str, provider_id: str, path: Path) -> ManagedFile:
    if provider_id:
        auth_path = codex_home() / CODEX_AUTH_FILE
        with _rollback_files(((auth_path, True), (_created_path(auth_path), True))):
            _drop_credentials_for(provider_id)
        # The config file still names the section; whether to clear it is the
        # caller's choice, so nothing else changes here.
        return read_state(cli)

    backup = _backup_path(path)
    created = _created_path(path)
    if backup.is_file():
        original = backup.read_text(encoding="utf-8", newline="")
        entries = (
            _codex_entries(path)
            if cli == "codex"
            else (
                (path, True),
                (backup, True),
                (created, True),
            )
        )
        with _rollback_files(entries):
            _atomic_write(path, original, private=True)
            backup.unlink()
            # The backup restores the config file only; a credential lives in
            # auth.json, which AstrBot has no earlier version of to put back.
            if cli == "codex":
                _drop_stored_credentials()
        return read_state(cli)

    if not path.is_file():
        entries = (
            _codex_entries(path)
            if cli == "codex"
            else (
                (path, False),
                (created, True),
            )
        )
        with _rollback_files(entries):
            created.unlink(missing_ok=True)
            if cli == "codex":
                _drop_stored_credentials()
        return read_state(cli)

    if cli == "claude_code":
        payload = _read_json_object(path)
        env = payload.get("env")
        if not _claude_managed(path, env if isinstance(env, Mapping) else {}):
            return read_state(cli)
        if isinstance(env, Mapping):
            env = dict(env)
            for key in _CLAUDE_MANAGED_KEYS:
                env.pop(key, None)
            if env:
                payload["env"] = env
            else:
                payload.pop("env", None)
        with _rollback_files(((path, False), (created, True))):
            if not payload and created.is_file():
                path.unlink()
            else:
                _atomic_write(
                    path,
                    json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    private=False,
                )
            created.unlink(missing_ok=True)
        return read_state(cli)

    current = path.read_text(encoding="utf-8")
    remaining = _strip_managed_block(current)
    remove_file = not remaining.strip() and created.is_file()
    if remaining == current and not created.is_file():
        with _rollback_files(_codex_entries(path)):
            _drop_stored_credentials()
        return read_state(cli)
    if not remove_file:
        tomllib.loads(remaining)
    with _rollback_files(_codex_entries(path)):
        if remove_file:
            path.unlink()
        else:
            _atomic_write(path, remaining, private=False)
        created.unlink(missing_ok=True)
        _drop_stored_credentials()
    return read_state(cli)


def _drop_credentials_for(provider_id: str) -> None:
    """Forget one provider's stored credential."""
    auth_path = codex_home() / CODEX_AUTH_FILE
    if not auth_path.is_file():
        return
    auth = _read_json_object(auth_path)
    key = credential_env_name(provider_id)
    if key not in auth:
        return
    auth.pop(key, None)
    _write_codex_auth(auth_path, auth)


def _drop_stored_credentials() -> None:
    """Remove every Codex credential AstrBot put in ``auth.json``.

    Matched on the section's own prefix rather than on a name built from one
    provider id: the section may name a variable an earlier version wrote, and
    leaving a key behind is the one outcome worth being wide about.
    """
    auth_path = codex_home() / CODEX_AUTH_FILE
    created = _created_path(auth_path)
    if not auth_path.is_file():
        created.unlink(missing_ok=True)
        return
    auth = _read_json_object(auth_path)
    stored = [key for key in auth if key.upper().startswith(_CODEX_KEY_PREFIX)]
    if not stored:
        if not auth and created.is_file():
            auth_path.unlink(missing_ok=True)
        created.unlink(missing_ok=True)
        return
    for key in stored:
        auth.pop(key, None)
    _write_codex_auth(auth_path, auth)
