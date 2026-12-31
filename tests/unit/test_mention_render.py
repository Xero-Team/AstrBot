from types import SimpleNamespace

from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.agent.message import TextPart
from astrbot.core.message.components import Mention, MentionAll, Plain, Reply
from astrbot.core.message.mention_render import (
    follow_up_text,
    render_mention_body,
    supplement_mention_display,
)
from astrbot.core.platform.message_type import MessageType


def _event(
    components,
    *,
    message_type: MessageType = MessageType.GROUP_MESSAGE,
    self_id: str = "bot-1",
    message_str: str = "",
    outline: str = "",
    extras: dict | None = None,
):
    event_extras = dict(extras or {})

    class Event:
        message_obj = SimpleNamespace(
            type=message_type,
            message=components,
            self_id=self_id,
        )

        def get_message_type(self):
            return message_type

        def get_self_id(self):
            return self_id

        def get_extra(self, key: str, default=None):
            return event_extras.get(key, default)

        def set_extra(self, key: str, value) -> None:
            event_extras[key] = value

        def get_message_str(self) -> str:
            return message_str

        def get_message_outline(self) -> str:
            return outline

    return Event()


def _group_event(components, **kwargs):
    return _event(components, **kwargs)


def test_render_mention_body_keeps_ordered_mentions_and_consumes_prefix():
    event = _group_event(
        [
            Plain("/ "),
            Mention(target="bot-1", name="Bot"),
            Plain(" and "),
            Mention(target="other", name="Alice"),
            MentionAll(name="everyone"),
            Mention(target="all"),
            Plain(" "),
            Mention(target="42"),
        ]
    )

    assert render_mention_body(event, ["/"]) == (
        "@Bot and @Alice @42",
        "Bot",
    )


def test_render_mention_body_is_group_mention_only():
    private_event = _event(
        [Mention(target="bot-1", name="Bot")],
        message_type=MessageType.FRIEND_MESSAGE,
    )
    plain_event = _group_event([Plain("hello")])
    everyone_event = _group_event([MentionAll(name="all")])
    mismatch_event = _group_event(
        [Plain("hello "), Mention(target="bot-1", name="Bot")]
    )

    assert render_mention_body(private_event, []) is None
    assert render_mention_body(plain_event, []) is None
    assert render_mention_body(everyone_event, []) is None
    assert render_mention_body(mismatch_event, ["/"]) is None


def test_render_mention_body_tolerates_partial_events():
    fallback_event = SimpleNamespace(
        message_obj=SimpleNamespace(
            type=MessageType.GROUP_MESSAGE,
            self_id="bot-1",
            message=[Mention(target="bot-1", name="")],
        )
    )
    missing_message_event = SimpleNamespace(
        message_obj=SimpleNamespace(type=MessageType.GROUP_MESSAGE)
    )

    assert render_mention_body(fallback_event, []) == ("@bot-1", "bot-1")
    assert render_mention_body(missing_message_event, []) is None
    assert render_mention_body(SimpleNamespace(), []) is None


def test_supplement_mention_display_replaces_prompt_and_adds_temp_reminder():
    event = _group_event(
        [Plain("/ "), Mention(target="bot-1", name="Bot"), Plain(" hello")],
        extras={"_consumed_route_prefix": "/"},
    )
    req = ProviderRequest(prompt="")

    supplement_mention_display(event, req, prompt_has_text=False)

    assert req.prompt == "@Bot hello"
    reminder = req.extra_user_content_parts[-1]
    assert isinstance(reminder, TextPart)
    assert reminder.is_temp is True
    assert reminder.text == (
        "<system_reminder>@Bot refers to you (Your ID: bot-1).</system_reminder>"
    )


def test_supplement_mention_display_keeps_default_prompt_and_appends_body():
    event = _group_event([Mention(target="bot-1", name="Bot"), Plain(" hi")])
    req = ProviderRequest(
        prompt="[Image caption default]",
        extra_user_content_parts=[],
    )

    supplement_mention_display(event, req, prompt_has_text=False)

    assert req.prompt == "[Image caption default]"
    assert [part.text for part in req.extra_user_content_parts] == [
        "@Bot hi",
        "<system_reminder>@Bot refers to you (Your ID: bot-1).</system_reminder>",
    ]


def test_render_mention_body_preserves_separator_after_consumed_prefix():
    event = _group_event([Mention(target="bot-1", name="Bot"), Plain(" /hello")])

    assert render_mention_body(event, ["/"]) == ("@Bot hello", "Bot")


def test_supplement_mention_display_keeps_payload_after_mention_prefix():
    event = _group_event(
        [Mention(target="bot-1", name="Bot"), Plain(" /hello")],
        message_str="hello",
        extras={"_consumed_route_prefix": "/"},
    )
    req = ProviderRequest(prompt="")

    supplement_mention_display(event, req, prompt_has_text=True)

    assert req.prompt == "@Bot hello"


def test_supplement_mention_display_strips_fullwidth_consumed_prefix():
    event = _group_event(
        [Mention(target="bot-1", name="Bot"), Plain("／ hello")],
        message_str="hello",
        extras={"_consumed_route_prefix": "／"},
    )
    req = ProviderRequest(prompt="")

    supplement_mention_display(event, req, prompt_has_text=True)

    assert req.prompt == "@Bot hello"
    reminder = req.extra_user_content_parts[-1]
    assert isinstance(reminder, TextPart)
    assert reminder.text == (
        "<system_reminder>@Bot refers to you (Your ID: bot-1).</system_reminder>"
    )


def test_supplement_mention_display_noops_without_renderable_mention():
    event = _group_event([Plain("hello")])
    req = ProviderRequest(prompt="hello")

    supplement_mention_display(event, req, prompt_has_text=True)

    assert req.prompt == "hello"
    assert req.extra_user_content_parts == []


def test_follow_up_text_renders_mentions_with_quoted_reply():
    event = _group_event(
        [
            Plain("/ "),
            Mention(target="bot-1", name="Bot"),
            Plain(" there"),
            Reply(
                id="r",
                sender_nickname="Alice",
                chain=[Plain("Tomorrow at ten.")],
            ),
        ],
        message_str="hello",
        extras={"_consumed_route_prefix": "/"},
    )

    text, reminder = follow_up_text(event)

    assert text == (
        "@Bot there\n\n<Quoted Message>\n(Alice): Tomorrow at ten.\n</Quoted Message>"
    )
    assert reminder == (
        "<system_reminder>@Bot refers to you (Your ID: bot-1).</system_reminder>"
    )


def test_follow_up_text_uses_quoted_reply_when_message_has_no_text():
    event = _group_event(
        [Reply(id="r", chain=[Plain("quoted only")])],
        message_str="",
        outline="outline only",
    )

    text, reminder = follow_up_text(event)

    assert text == "<Quoted Message>\nquoted only\n</Quoted Message>"
    assert reminder is None


def test_follow_up_text_blank_message_uses_outline_and_keeps_reminder():
    event = _group_event(
        [Mention(target="bot-1", name="Bot"), Plain(" hi")],
        message_str="",
        outline="outline only",
    )

    text, reminder = follow_up_text(event)

    assert text == "outline only"
    assert reminder == (
        "<system_reminder>@Bot refers to you (Your ID: bot-1).</system_reminder>"
    )


def test_follow_up_text_falls_back_for_partial_event():
    event = SimpleNamespace(
        get_extra=lambda _key, default=None: default,
        get_message_str=lambda: "  fallback text  ",
    )

    assert follow_up_text(event) == ("  fallback text  ", None)


def test_follow_up_text_uses_outline_without_mention():
    event = _group_event(
        [Plain("hello")],
        message_str="",
        outline="outline only",
    )

    assert follow_up_text(event) == ("outline only", None)
