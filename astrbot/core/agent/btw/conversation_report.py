"""Compose the completion report a finished work task ends with.

The work loop hands its result to the conversation loop, and the conversation
loop is what the user actually hears from.  This module is the one place that
decides what that report says, so the status a report shows and the status the
work loop records come from the same reading of the same run.
"""

from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from dataclasses import replace

from astrbot.core.agent.run_state import WORK_INTERMEDIATE_EXTRA, stop_requested
from astrbot.core.message.message_event_result import (
    MessageChain,
    ResultContentType,
)

from . import i18n as work_i18n
from .types import (
    WORK_REPORT_EXTRA,
    WorkSession,
    WorkSessionStatus,
    resolve_run_status,
)

_STREAM_REPORT_COMPOSED_EXTRA = "btw_work_report_stream_composed"


def report_text(
    locale: str,
    status: WorkSessionStatus,
    artifacts: Sequence[str],
) -> str:
    """Return the report line for one finished task.

    Args:
        locale: The locale the report is written in.
        status: The status the run ended in.
        artifacts: The paths the run produced, when it produced any.

    Returns:
        The status line, followed by the artifact paths when there are any.
    """
    lines = [work_i18n.text(locale, f"btw.work.report.{status}")]
    if artifacts:
        lines.append(work_i18n.text(locale, "btw.work.report.artifacts"))
        lines.extend(f"- {path}" for path in artifacts)
    return "\n".join(lines)


def _report_marker(event, session: WorkSession | None, locale: str) -> MessageChain:
    """Read status and files when execution reaches the final output."""
    status = resolve_run_status(event, produced=True)
    artifacts = session.artifacts if session is not None else []
    event.set_extra(WORK_REPORT_EXTRA, True)
    return MessageChain().message(f"\n\n{report_text(locale, status, artifacts)}")


async def _stream_with_report(
    stream: AsyncGenerator, event, session: WorkSession | None, locale: str
) -> AsyncGenerator:
    """Append a final chunk only after normal exhaustion of the original stream."""
    structured_error = False
    async with aclosing(stream):
        async for chunk in stream:
            if getattr(chunk, "type", None) == "chatui_error":
                structured_error = True
            yield chunk
    if (
        not structured_error
        and not stop_requested(event)
        and not event.get_extra(WORK_REPORT_EXTRA)
    ):
        yield _report_marker(event, session, locale)


def compose_work_report(
    event,
    session: WorkSession | None,
    locale: str,
) -> bool:
    """Append this run's completion report to its final result.

    Tool preambles and structured WebChat errors keep their original protocol.
    Streams resolve their report after the last chunk, before transport completion.

    Args:
        event: The work event whose result is about to be delivered.
        session: The work session the run belongs to, while it is still known.
        locale: The locale the report is written in.

    Returns:
        Whether the report was added to the event's result.
    """
    if event.get_extra(WORK_REPORT_EXTRA) or event.get_extra(WORK_INTERMEDIATE_EXTRA):
        return False
    result = event.get_result()
    if result is None or result.type == "chatui_error" or stop_requested(event):
        return False
    if result.result_content_type is ResultContentType.STREAMING_RESULT:
        if result.async_stream is None or event.get_extra(
            _STREAM_REPORT_COMPOSED_EXTRA
        ):
            return False
        event.set_extra(_STREAM_REPORT_COMPOSED_EXTRA, True)
        event.set_result(
            replace(
                result,
                async_stream=_stream_with_report(
                    result.async_stream, event, session, locale
                ),
            )
        )
        return True
    marker = _report_marker(event, session, locale)
    event.set_result(replace(result, chain=[*(result.chain or []), *marker.chain]))
    return True
