from astrbot import logger
from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.conversation_mgr import ConversationManager, load_sanitized_history
from astrbot.core.platform.astr_message_event import AstrMessageEvent


async def persist_agent_history(
    conversation_manager: ConversationManager,
    *,
    event: AstrMessageEvent,
    req: ProviderRequest,
    summary_note: str,
    assistant_history_committer: object | None = None,
) -> None:
    """Persist agent interaction into conversation history.

    The current stored history is reloaded under the conversation lock so a
    compaction or another committed turn that landed while the background run
    was active is preserved.
    """
    if not req or not req.conversation:
        return

    cid = req.conversation.cid
    async with conversation_manager.history_lock(cid):
        raw_history = req.conversation.history
        latest = await conversation_manager.get_conversation(
            event.unified_msg_origin,
            cid,
        )
        latest_history = getattr(latest, "history", None)
        if isinstance(latest_history, str):
            raw_history = latest_history
        history = []
        try:
            history = load_sanitized_history(raw_history)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to parse conversation history: %s", exc)
        history.append(
            {"role": "user", "content": "Output your last task result below."}
        )
        history.append({"role": "assistant", "content": summary_note})
        await conversation_manager.update_conversation(
            event.unified_msg_origin,
            cid,
            history=history,
        )
        remember = getattr(assistant_history_committer, "remember_history", None)
        if callable(remember):
            remember(cid, history)
