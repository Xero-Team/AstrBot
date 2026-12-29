"""日志系统，统一将标准 logging 输出转发到 loguru。"""

import asyncio
import errno
import json
import logging
import os
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger as _raw_loguru_logger
from opentelemetry.trace import format_span_id, format_trace_id, get_current_span

from astrbot.core.config.default import VERSION
from astrbot.core.utils.astrbot_path import (
    get_astrbot_config_path,
    get_astrbot_data_path,
)
from astrbot.core.utils.console_sink import BoundedConsoleSink
from astrbot.core.utils.error_redaction import redact_sensitive_text
from astrbot.core.utils.telemetry import bounded_attributes, bounded_text

CACHED_SIZE = 500
PLUGIN_LOGGER_PREFIX = "astrbot.plugin."
PLUGIN_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
LOG_CATEGORIES = frozenset({"system", "user_chat", "platform_send", "security"})
LOG_PRIVACY = frozenset({"public", "internal", "private"})
_SANITIZED_ATTR = "astrbot_sanitized"
_UNPRINTABLE_LOG_MESSAGE = "<unprintable log message>"
_UNPRINTABLE_EXCEPTION = "<unprintable exception>"


@dataclass
class LogContext:
    """Platform metadata attached to logs emitted inside an async operation.

    Attributes:
        platform_id: Unique configured platform instance ID.
        platform_type: Platform adapter type, such as ``telegram``.
        active: Whether copied async contexts may still use this metadata.
    """

    platform_id: str | None
    platform_type: str | None
    active: bool = True


_log_context: ContextVar[LogContext | None] = ContextVar(
    "astrbot_log_context",
    default=None,
)


@contextmanager
def log_context(
    platform_id: str | None,
    platform_type: str | None,
) -> Iterator[None]:
    """Bind platform metadata to logs in the current execution context.

    Copied contexts share the same mutable object. Marking it inactive on exit
    prevents detached tasks from retaining stale event platform metadata.

    Args:
        platform_id: Unique configured platform instance ID.
        platform_type: Platform adapter type.

    Yields:
        Control while the platform metadata is active.
    """
    context = LogContext(platform_id=platform_id, platform_type=platform_type)
    token = _log_context.set(context)
    try:
        yield
    finally:
        context.active = False
        _log_context.reset(token)


def _new_event_id() -> str:
    value = uuid.uuid4()
    return str(getattr(value, "hex", value))


if TYPE_CHECKING:
    from loguru import Record


def _formatted_log_message(record: logging.LogRecord) -> str:
    try:
        return record.getMessage()
    except Exception:
        return _UNPRINTABLE_LOG_MESSAGE


def _format_exception_text(exc_info: Any) -> str:
    try:
        return logging.Formatter().formatException(exc_info)
    except Exception:
        return _UNPRINTABLE_EXCEPTION


def sanitize_log_record(record: logging.LogRecord) -> logging.LogRecord:
    """Redact a logging record before it reaches any sink.

    Args:
        record: The original logging record. Mutated in place.

    Returns:
        The same record after redaction. A second call is a no-op.
    """
    if getattr(record, _SANITIZED_ATTR, False):
        return record

    formatted = _formatted_log_message(record)
    record.msg = redact_sensitive_text(formatted)
    record.args = ()
    if record.exc_info:
        record.exc_text = redact_sensitive_text(_format_exception_text(record.exc_info))
    elif record.exc_text:
        record.exc_text = redact_sensitive_text(record.exc_text)
    if record.stack_info:
        record.stack_info = redact_sensitive_text(record.stack_info)
    record.exc_info = None
    setattr(record, _SANITIZED_ATTR, True)
    return record


def sanitize_log_payload(obj: Any) -> Any:
    """Return a redacted deep copy of a structured log payload.

    Args:
        obj: Mapping, sequence, or nested structure to copy.

    Returns:
        A new object with string values redacted. Non-strings are unchanged.
    """
    if isinstance(obj, dict):
        return {key: sanitize_log_payload(value) for key, value in obj.items()}
    if isinstance(obj, list):
        return [sanitize_log_payload(value) for value in obj]
    if isinstance(obj, tuple):
        return tuple(sanitize_log_payload(value) for value in obj)
    if isinstance(obj, str):
        return redact_sensitive_text(obj)
    return obj


def _redacted_loguru_message(record: logging.LogRecord) -> str:
    message = record.getMessage()
    if record.exc_text:
        if not message.endswith("\n"):
            message += "\n"
        message += record.exc_text
    if record.stack_info:
        if not message.endswith("\n"):
            message += "\n"
        message += record.stack_info
    return message


class _LogRecordSanitizeFilter(logging.Filter):
    """Redact logging records at logger and handler boundaries."""

    def filter(self, record: logging.LogRecord) -> bool:
        sanitize_log_record(record)
        return True


class _RecordEnricherFilter(logging.Filter):
    """为 logging.LogRecord 注入 AstrBot 日志字段。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name.startswith(PLUGIN_LOGGER_PREFIX):
            plugin_name = record.name.removeprefix(PLUGIN_LOGGER_PREFIX)
            record.plugin_tag = f"[{plugin_name}]"
            record.source = "plugin"
            record.plugin_name = plugin_name
        else:
            # Framework code sometimes reports on behalf of a plugin: for
            # example, the plugin loader logs why a plugin failed to load.
            # Such call sites pass ``extra={"plugin_name": ...}`` so the WebUI
            # can list the plugin in the log filter and tag the line with it.
            explicit_plugin_name = getattr(record, "plugin_name", None)
            is_plugin = _is_plugin_path(record.pathname)
            if explicit_plugin_name:
                record.plugin_tag = f"[{explicit_plugin_name}]"
                record.source = "plugin"
                record.plugin_name = explicit_plugin_name
            else:
                record.plugin_tag = "[Plug]" if is_plugin else "[Core]"
                record.source = "plugin" if is_plugin else "core"
                record.plugin_name = None
        record.short_levelname = _get_short_level_name(record.levelname)
        record.astrbot_version_tag = (
            f" [v{VERSION}]" if record.levelno >= logging.WARNING else ""
        )
        record.source_file = _build_source_file(record.pathname)
        record.source_line = record.lineno
        record.is_trace = record.name == "astrbot.trace"
        category = str(getattr(record, "category", "system") or "system")
        record.category = category if category in LOG_CATEGORIES else "system"
        privacy = str(getattr(record, "privacy", "internal") or "internal")
        record.privacy = privacy if privacy in LOG_PRIVACY else "internal"
        record.event_id = str(getattr(record, "event_id", "") or _new_event_id())
        record.timestamp = float(getattr(record, "timestamp", record.created))
        record.platform = getattr(record, "platform", None)
        record.conversation_id = getattr(record, "conversation_id", None)
        record.sender_id = getattr(record, "sender_id", None)
        context = _log_context.get()
        if context is not None and context.active:
            context_platform_id = context.platform_id
            context_platform_type = context.platform_type
        else:
            context_platform_id = None
            context_platform_type = None
        record.platform_id = getattr(record, "platform_id", None) or context_platform_id
        record.platform_type = (
            getattr(record, "platform_type", None) or context_platform_type
        )
        record.summary = redact_sensitive_text(
            str(getattr(record, "summary", record.getMessage()))[:512]
        )
        span = get_current_span()
        # Copied task contexts can still reference a span after its execution ends.
        if span.is_recording():
            trace_context = span.get_span_context()
            record.trace_id = format_trace_id(trace_context.trace_id)
            record.span_id = format_span_id(trace_context.span_id)
        return True


class _QueueAnsiColorFilter(logging.Filter):
    """Attach ANSI color prefix for WebUI console rendering."""

    _LEVEL_COLOR = {
        "DEBUG": "\u001b[1;34m",
        "INFO": "\u001b[1;36m",
        "WARNING": "\u001b[1;33m",
        "ERROR": "\u001b[31m",
        "CRITICAL": "\u001b[1;31m",
    }

    def filter(self, record: logging.LogRecord) -> bool:
        record.ansi_prefix = self._LEVEL_COLOR.get(record.levelname, "\u001b[0m")
        record.ansi_reset = "\u001b[0m"
        return True


def _is_plugin_path(pathname: str | None) -> bool:
    if not pathname:
        return False
    norm_path = os.path.normpath(pathname)
    return ("data/plugins" in norm_path) or ("astrbot/builtin_stars/" in norm_path)


_SHORT_LEVEL_NAMES = {
    "DEBUG": "DBUG",
    "INFO": "INFO",
    "WARNING": "WARN",
    "ERROR": "ERRO",
    "CRITICAL": "CRIT",
}


def _get_short_level_name(level_name: str) -> str:
    return _SHORT_LEVEL_NAMES.get(level_name, level_name[:4].upper())


def _build_source_file(pathname: str | None) -> str:
    if not pathname:
        return "unknown"
    dirname = os.path.dirname(pathname)
    return (
        os.path.basename(dirname) + "." + os.path.basename(pathname).replace(".py", "")
    )


def _sanitize_loguru_record(record: Record) -> None:
    message = record["message"]
    if isinstance(message, str):
        record["message"] = redact_sensitive_text(message)
    extra = record["extra"]
    summary = extra.get("summary")
    if isinstance(summary, str):
        extra["summary"] = redact_sensitive_text(summary)


def _non_trace_sink_filter(record: Record) -> bool:
    _sanitize_loguru_record(record)
    return not record["extra"].get("is_trace", False)


def _trace_sink_filter(record: Record) -> bool:
    _sanitize_loguru_record(record)
    return bool(record["extra"].get("is_trace", False))


def _patch_record(record: Record) -> None:
    extra = record["extra"]
    extra.setdefault("plugin_tag", "[Core]")
    extra.setdefault("short_levelname", _get_short_level_name(record["level"].name))
    level_no = record["level"].no
    extra.setdefault("astrbot_version_tag", f" [v{VERSION}]" if level_no >= 30 else "")
    extra.setdefault("source_file", _build_source_file(record["file"].path))
    extra.setdefault("source_line", record["line"])
    extra.setdefault("is_trace", False)
    extra.setdefault("category", "system")
    extra.setdefault("privacy", "internal")
    extra.setdefault("event_id", _new_event_id())
    extra.setdefault("timestamp", time.time())
    extra.setdefault("platform", None)
    extra.setdefault("conversation_id", None)
    extra.setdefault("sender_id", None)
    extra.setdefault("source", "core")
    extra.setdefault("plugin_name", None)
    extra.setdefault("platform_id", None)
    extra.setdefault("platform_type", None)
    extra.setdefault(
        "trace_tag",
        (
            f" [trace_id={extra['trace_id']} span_id={extra.get('span_id', '')}]"
            if extra.get("trace_id")
            else ""
        ),
    )
    _sanitize_loguru_record(record)
    extra.setdefault("summary", redact_sensitive_text(str(record["message"])[:512]))


_loguru = _raw_loguru_logger.patch(_patch_record)


class _SafeConsoleStream:
    """Write console logs without crashing on stream encoding mismatches."""

    def __init__(self, stream) -> None:
        self._stream = stream
        self._broken_pipe = False

    def write(self, message: str) -> None:
        if self._broken_pipe:
            return

        try:
            try:
                self._stream.write(message)
            except UnicodeEncodeError:
                encoding = getattr(self._stream, "encoding", None) or "utf-8"
                safe_bytes = message.encode(encoding, errors="backslashreplace")
                if hasattr(self._stream, "buffer"):
                    self._stream.buffer.write(safe_bytes)
                else:
                    self._stream.write(safe_bytes.decode(encoding, errors="ignore"))
        except BrokenPipeError:
            self._broken_pipe = True
        except OSError as exc:
            if exc.errno != errno.EPIPE:
                raise
            self._broken_pipe = True

    def flush(self) -> None:
        if self._broken_pipe:
            return

        if hasattr(self._stream, "flush"):
            try:
                self._stream.flush()
            except BrokenPipeError:
                self._broken_pipe = True
            except OSError as exc:
                if exc.errno != errno.EPIPE:
                    raise
                self._broken_pipe = True

    def isatty(self) -> bool:
        if hasattr(self._stream, "isatty"):
            return bool(self._stream.isatty())
        return False

    @property
    def encoding(self) -> str | None:
        return getattr(self._stream, "encoding", None)

    @property
    def raw_stream(self):
        return self._stream

    @property
    def closed(self) -> bool:
        return bool(getattr(self._stream, "closed", False))

    def fileno(self) -> int:
        return self._stream.fileno()


class _LoguruInterceptHandler(logging.Handler):
    """将 logging 记录转发到 loguru。"""

    def emit(self, record: logging.LogRecord) -> None:
        record = sanitize_log_record(record)
        try:
            level: str | int = _loguru.level(record.levelname).name
        except ValueError:
            level = record.levelno

        payload = {
            "plugin_tag": getattr(record, "plugin_tag", "[Core]"),
            "short_levelname": getattr(
                record,
                "short_levelname",
                _get_short_level_name(record.levelname),
            ),
            "astrbot_version_tag": getattr(record, "astrbot_version_tag", ""),
            "source_file": getattr(
                record, "source_file", _build_source_file(record.pathname)
            ),
            "source_line": getattr(record, "source_line", record.lineno),
            "is_trace": getattr(record, "is_trace", record.name == "astrbot.trace"),
            "category": getattr(record, "category", None) or "system",
            "source": getattr(record, "source", "core"),
            "plugin_name": getattr(record, "plugin_name", None),
            "platform_id": getattr(record, "platform_id", None),
            "platform_type": getattr(record, "platform_type", None),
            "trace_id": getattr(record, "trace_id", None),
            "span_id": getattr(record, "span_id", None),
        }

        _loguru.bind(**payload).opt(exception=False).log(
            level,
            "{}",
            _redacted_loguru_message(record),
        )


class LogBroker:
    """日志代理类，用于缓存和分发日志消息。"""

    def __init__(self) -> None:
        self.log_cache = deque(maxlen=CACHED_SIZE)
        self.subscribers: list[asyncio.Queue] = []
        self._subscriber_lock = threading.Lock()
        self._subscriber_loops: dict[
            asyncio.Queue, asyncio.AbstractEventLoop | None
        ] = {}
        self._pending_callbacks: dict[asyncio.Queue, int] = {}

    def register(self) -> asyncio.Queue:
        q = asyncio.Queue(maxsize=CACHED_SIZE + 10)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        with self._subscriber_lock:
            self.subscribers.append(q)
            self._subscriber_loops[q] = loop
            self._pending_callbacks[q] = 0
        return q

    def unregister(self, q: asyncio.Queue) -> None:
        with self._subscriber_lock:
            if q in self.subscribers:
                self.subscribers.remove(q)
            self._subscriber_loops.pop(q, None)
            self._pending_callbacks.pop(q, None)

    def publish(self, log_entry: dict) -> None:
        sanitized = sanitize_log_payload(log_entry)
        if sanitized.get("type") != "trace":
            self.log_cache.append(sanitized)
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        for q in tuple(self.subscribers):
            owner = self._subscriber_loops.get(q)
            if owner is None or owner is current_loop:
                try:
                    q.put_nowait(sanitized)
                except asyncio.QueueFull:
                    # A subscriber that cannot keep up drops this entry; log
                    # streaming is best-effort and must never block publishing.
                    continue
                continue
            # Reserve space before scheduling so queued callbacks stay bounded.
            with self._subscriber_lock:
                if (
                    q not in self._pending_callbacks
                    or q.qsize() + self._pending_callbacks[q] >= q.maxsize
                    or owner.is_closed()
                ):
                    continue
                self._pending_callbacks[q] += 1

            def enqueue(queue=q, entry=sanitized):
                with self._subscriber_lock:
                    if queue not in self._pending_callbacks:
                        return
                    self._pending_callbacks[queue] -= 1
                try:
                    queue.put_nowait(entry)
                except asyncio.QueueFull:
                    # The consumer's bounded queue is full; dropping one
                    # best-effort log entry is preferable to unbounded growth.
                    return

            try:
                owner.call_soon_threadsafe(enqueue)
            except RuntimeError:
                with self._subscriber_lock:
                    if q in self._pending_callbacks:
                        self._pending_callbacks[q] -= 1


class LogQueueHandler(logging.Handler):
    """日志处理器，用于将日志消息发送到 LogBroker。"""

    def __init__(self, log_broker: LogBroker) -> None:
        super().__init__()
        self.log_broker = log_broker

    def emit(self, record: logging.LogRecord) -> None:
        record = sanitize_log_record(record)
        timestamp = float(getattr(record, "timestamp", record.created))
        category = str(getattr(record, "category", "system") or "system")
        privacy = str(getattr(record, "privacy", "internal") or "internal")
        summary = redact_sensitive_text(
            str(getattr(record, "summary", record.getMessage()))[:512]
        )
        log_entry = redact_sensitive_text(self.format(record))
        self.log_broker.publish(
            {
                "level": record.levelname,
                "time": timestamp,
                "timestamp": timestamp,
                "data": bounded_text(log_entry),
                "severity_text": record.levelname,
                "severity_number": {10: 5, 20: 9, 30: 13, 40: 17, 50: 21}.get(
                    record.levelno, 0
                ),
                "body": bounded_text(record.getMessage()),
                **(
                    {
                        "trace_id": getattr(record, "trace_id", None),
                        "span_id": getattr(record, "span_id", None),
                        "trace_flags": 1,
                    }
                    if getattr(record, "trace_id", None)
                    else {}
                ),
                "attributes": bounded_attributes(
                    {
                        "astrbot.category": category,
                        "astrbot.source": getattr(record, "source", "core"),
                        "astrbot.plugin_name": getattr(record, "plugin_name", None),
                        "astrbot.platform_id": getattr(record, "platform_id", None),
                        "astrbot.platform_type": getattr(record, "platform_type", None),
                        "code.file.path": getattr(record, "pathname", None),
                        "code.line.number": getattr(record, "lineno", None),
                    }
                ),
                "resource": {
                    "attributes": {
                        "service.name": "astrbot",
                        "service.version": VERSION,
                    }
                },
                "instrumentation_scope": {"name": record.name},
                "category": category if category in LOG_CATEGORIES else "system",
                "privacy": privacy if privacy in LOG_PRIVACY else "internal",
                "event_id": str(getattr(record, "event_id", "") or _new_event_id()),
                "platform": getattr(record, "platform", None),
                "conversation_id": getattr(record, "conversation_id", None),
                "sender_id": getattr(record, "sender_id", None),
                "summary": summary,
                "source": getattr(record, "source", "core"),
                "plugin_name": getattr(record, "plugin_name", None),
                "platform_id": getattr(record, "platform_id", None),
                "platform_type": getattr(record, "platform_type", None),
            },
        )


class LogManager:
    _LOGGER_HANDLER_FLAG = "_astrbot_loguru_handler"
    _ENRICH_FILTER_FLAG = "_astrbot_enrich_filter"
    _SANITIZE_FILTER_FLAG = "_astrbot_sanitize_filter"

    _configured = False
    _console_sink_id: int | None = None
    _console_output: BoundedConsoleSink | None = None
    _file_sink_id: int | None = None
    _plugin_logger_names: set[str] = set()
    _plugin_level_overrides: dict[str, str] | None = None
    _log_broker: LogBroker | None = None
    _NOISY_LOGGER_LEVELS: dict[str, int] = {
        "aiosqlite": logging.WARNING,
        "filelock": logging.WARNING,
        "asyncio": logging.WARNING,
        "tzlocal": logging.WARNING,
        "apscheduler": logging.WARNING,
        "httpx": logging.WARNING,
        "httpcore": logging.WARNING,
    }

    @classmethod
    def _default_log_path(cls) -> str:
        return os.path.join(get_astrbot_data_path(), "logs", "astrbot.log")

    @classmethod
    def _resolve_log_path(cls, configured_path: str | None) -> str:
        if not configured_path:
            return cls._default_log_path()
        if os.path.isabs(configured_path):
            return configured_path
        return os.path.join(get_astrbot_data_path(), configured_path)

    @classmethod
    def _setup_loguru(cls) -> None:
        if cls._configured:
            return

        _loguru.remove()
        if cls._console_output is None:
            cls._console_output = BoundedConsoleSink(_SafeConsoleStream(sys.stdout))
        cls._console_sink_id = _loguru.add(
            cls._console_output,
            level="DEBUG",
            colorize=cls._console_output.isatty(),
            diagnose=False,
            backtrace=False,
            filter=_non_trace_sink_filter,
            format=(
                "<green>[{time:YYYY-MM-DD HH:mm:ss.SSS}]</green> {extra[plugin_tag]} "
                "<level>[{extra[short_levelname]}]</level>{extra[astrbot_version_tag]} "
                "[{extra[source_file]}:{extra[source_line]}]: <level>{message}</level>"
            ),
        )
        cls._configured = True

    @classmethod
    def get_console_status(cls) -> dict | None:
        """Read console counters for diagnostics without logging to the console.

        Returns:
            Current console status, or None before console setup.
        """
        if cls._console_output is None:
            return None
        return cls._console_output.get_status()

    @classmethod
    def _setup_root_bridge(cls) -> None:
        root_logger = logging.getLogger()

        has_handler = any(
            getattr(handler, cls._LOGGER_HANDLER_FLAG, False)
            for handler in root_logger.handlers
        )
        if not has_handler:
            handler = _LoguruInterceptHandler()
            setattr(handler, cls._LOGGER_HANDLER_FLAG, True)
            root_logger.addHandler(handler)
        root_logger.setLevel(logging.DEBUG)
        cls._ensure_logger_sanitize_filter(root_logger)
        for name, level in cls._NOISY_LOGGER_LEVELS.items():
            logging.getLogger(name).setLevel(level)

    @classmethod
    def _ensure_logger_enricher_filter(cls, logger: logging.Logger) -> None:
        has_filter = any(
            getattr(existing_filter, cls._ENRICH_FILTER_FLAG, False)
            for existing_filter in logger.filters
        )
        if not has_filter:
            enrich_filter = _RecordEnricherFilter()
            setattr(enrich_filter, cls._ENRICH_FILTER_FLAG, True)
            logger.addFilter(enrich_filter)

    @classmethod
    def _ensure_logger_sanitize_filter(cls, logger: logging.Logger) -> None:
        has_filter = any(
            getattr(existing_filter, cls._SANITIZE_FILTER_FLAG, False)
            for existing_filter in logger.filters
        )
        if not has_filter:
            sanitize_filter = _LogRecordSanitizeFilter()
            setattr(sanitize_filter, cls._SANITIZE_FILTER_FLAG, True)
            logger.addFilter(sanitize_filter)

    @classmethod
    def _ensure_logger_intercept_handler(cls, logger: logging.Logger) -> None:
        has_handler = any(
            getattr(handler, cls._LOGGER_HANDLER_FLAG, False)
            for handler in logger.handlers
        )
        if not has_handler:
            handler = _LoguruInterceptHandler()
            setattr(handler, cls._LOGGER_HANDLER_FLAG, True)
            logger.addHandler(handler)

    @classmethod
    def GetLogger(cls, log_name: str = "default") -> logging.Logger:
        cls._setup_loguru()
        cls._setup_root_bridge()

        logger = logging.getLogger(log_name)
        cls._ensure_logger_enricher_filter(logger)
        cls._ensure_logger_sanitize_filter(logger)
        cls._ensure_logger_intercept_handler(logger)
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        return logger

    @classmethod
    def _plugin_log_levels_path(cls) -> Path:
        return Path(get_astrbot_config_path()) / "plugin_log_levels.json"

    @classmethod
    def _load_plugin_level_overrides(cls) -> dict[str, str]:
        """Load valid persisted plugin log-level overrides once per process."""
        if cls._plugin_level_overrides is None:
            cls._plugin_level_overrides = {}
            try:
                with cls._plugin_log_levels_path().open(encoding="utf-8") as handle:
                    data = json.load(handle)
                if isinstance(data, dict):
                    cls._plugin_level_overrides = {
                        str(name): str(level).upper()
                        for name, level in data.items()
                        if str(level).upper() in PLUGIN_LOG_LEVELS
                    }
            except OSError, ValueError:
                # Missing or corrupt overrides keep plugin loggers at core levels.
                logging.getLogger("astrbot").debug(
                    "Failed to load plugin log level overrides", exc_info=True
                )
        return cls._plugin_level_overrides

    @classmethod
    def get_plugin_log_level(cls, plugin_name: str) -> str | None:
        """Return a plugin override, or None when it follows the core level."""
        return cls._load_plugin_level_overrides().get(plugin_name)

    @classmethod
    def _effective_plugin_log_level(cls, plugin_name: str) -> int:
        if override := cls.get_plugin_log_level(plugin_name):
            return int(logging.getLevelName(override))
        global_level = logging.getLogger("astrbot").level
        return global_level if global_level > logging.NOTSET else logging.INFO

    @classmethod
    def get_plugin_logger(cls, plugin_name: str) -> logging.Logger:
        """Return the dedicated logger for one catalog-published plugin."""
        logger = cls.GetLogger(f"{PLUGIN_LOGGER_PREFIX}{plugin_name}")
        cls._plugin_logger_names.add(plugin_name)
        logger.setLevel(cls._effective_plugin_log_level(plugin_name))
        if cls._log_broker is not None:
            cls.set_queue_handler(logger, cls._log_broker)
        return logger

    @classmethod
    def set_plugin_log_level(cls, plugin_name: str, level: str | None) -> None:
        """Atomically persist and apply one plugin's log-level override."""
        overrides = dict(cls._load_plugin_level_overrides())
        if level is None:
            overrides.pop(plugin_name, None)
        else:
            normalized = level.upper()
            if normalized not in PLUGIN_LOG_LEVELS:
                raise ValueError(f"Invalid plugin log level: {level}")
            overrides[plugin_name] = normalized

        config_path = cls._plugin_log_levels_path()
        config_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=config_path.parent,
                prefix=f".{config_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temp_path = Path(handle.name)
                json.dump(overrides, handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            temp_path.replace(config_path)
        except BaseException:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
            raise

        cls._plugin_level_overrides = overrides
        if plugin_name in cls._plugin_logger_names:
            logging.getLogger(f"{PLUGIN_LOGGER_PREFIX}{plugin_name}").setLevel(
                cls._effective_plugin_log_level(plugin_name)
            )

    @classmethod
    def set_queue_handler(cls, logger: logging.Logger, log_broker: LogBroker) -> None:
        cls._log_broker = log_broker
        targets = [logger]
        if logger.name == "astrbot":
            targets.extend(
                logging.getLogger(f"{PLUGIN_LOGGER_PREFIX}{name}")
                for name in cls._plugin_logger_names
            )
            # Both application entry points initialize the core logger here.
            # Include Hypercorn so its records reach the dashboard broker too.
            targets.append(cls.GetLogger("hypercorn.error"))

        for target in targets:
            cls._ensure_logger_enricher_filter(target)
            cls._ensure_logger_sanitize_filter(target)
            if any(isinstance(handler, LogQueueHandler) for handler in target.handlers):
                continue
            handler = LogQueueHandler(log_broker)
            handler.setLevel(logging.DEBUG)
            handler.addFilter(_QueueAnsiColorFilter())
            handler.setFormatter(
                logging.Formatter(
                    "%(ansi_prefix)s[%(asctime)s.%(msecs)03d] %(plugin_tag)s [%(short_levelname)s]%(astrbot_version_tag)s "
                    "[%(source_file)s:%(source_line)d]: %(message)s%(ansi_reset)s",
                    datefmt="%Y-%m-%d %H:%M:%S",
                ),
            )
            target.addHandler(handler)

    @classmethod
    def _remove_sink(cls, sink_id: int | None) -> None:
        if sink_id is None:
            return
        try:
            _loguru.remove(sink_id)
        except ValueError:
            # Teardown is idempotent; the sink was already removed.
            logging.getLogger("astrbot").debug(
                "Skipped removing an already-removed log sink", exc_info=True
            )

    @classmethod
    def _add_file_sink(
        cls,
        *,
        file_path: str,
        level: int,
        max_mb: int | None,
        backup_count: int,
    ) -> int:
        os.makedirs(os.path.dirname(file_path) or ".", exist_ok=True)
        rotation = f"{max_mb} MB" if max_mb and max_mb > 0 else None
        retention = (
            backup_count if rotation and backup_count and backup_count > 0 else None
        )
        logging_level_name = logging.getLevelName(level)
        if isinstance(logging_level_name, int):
            logging_level_name = "INFO"
        return _loguru.add(
            file_path,
            level=logging_level_name,
            format=(
                "[{time:YYYY-MM-DD HH:mm:ss.SSS}] {extra[plugin_tag]} "
                "[{extra[short_levelname]}]{extra[astrbot_version_tag]} "
                "[{extra[source_file]}:{extra[source_line]}]: {message}"
            ),
            encoding="utf-8",
            rotation=rotation,
            retention=retention,
            enqueue=True,
            diagnose=False,
            backtrace=False,
            filter=_non_trace_sink_filter,
        )

    @classmethod
    def configure_logger(
        cls,
        logger: logging.Logger,
        config: dict | None,
        override_level: str | None = None,
    ) -> None:
        if not config:
            return

        level = override_level or (config.get("log") or {}).get("level")
        if level:
            try:
                logger.setLevel(level)
            except Exception:
                logger.setLevel(logging.INFO)

            configured_level = logging.getLevelName(logger.level)
            if cls._console_sink_id is not None and isinstance(configured_level, str):
                try:
                    if cls._console_output is None:
                        cls._console_output = BoundedConsoleSink(
                            _SafeConsoleStream(sys.stdout)
                        )
                    new_sink_id = _loguru.add(
                        cls._console_output,
                        level=configured_level,
                        colorize=cls._console_output.isatty(),
                        diagnose=False,
                        backtrace=False,
                        filter=_non_trace_sink_filter,
                        format=(
                            "<green>[{time:YYYY-MM-DD HH:mm:ss.SSS}]</green> {extra[plugin_tag]} "
                            "<level>[{extra[short_levelname]}]</level>"
                            "{extra[astrbot_version_tag]} "
                            "[{extra[source_file]}:{extra[source_line]}]: "
                            "<level>{message}</level>"
                        ),
                    )
                    cls._remove_sink(cls._console_sink_id)
                    cls._console_sink_id = new_sink_id
                except Exception as e:
                    logger.warning("Failed to replace console sink: %s", e)

            root_logger = logging.getLogger()
            root_logger.setLevel(logger.level)
            for name, noisy_level in cls._NOISY_LOGGER_LEVELS.items():
                logging.getLogger(name).setLevel(noisy_level)

            overrides = cls._load_plugin_level_overrides()
            for name in cls._plugin_logger_names:
                if name not in overrides:
                    logging.getLogger(f"{PLUGIN_LOGGER_PREFIX}{name}").setLevel(
                        logger.level
                    )

        log_config = config.get("log") or {}
        enable_file = bool(log_config.get("file_enable", False))
        file_path = log_config.get("file_path")
        max_mb = log_config.get("file_max_mb")

        cls._remove_sink(cls._file_sink_id)
        cls._file_sink_id = None

        if not enable_file:
            return

        try:
            cls._file_sink_id = cls._add_file_sink(
                file_path=cls._resolve_log_path(file_path),
                level=logger.level,
                max_mb=max_mb,
                backup_count=3,
            )
        except Exception as e:
            logger.error(f"Failed to add file sink: {e}")
