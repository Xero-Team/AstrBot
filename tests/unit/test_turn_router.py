"""Pure-function tests for inbound turn routing."""

from astrbot.core.command import (
    CommandCatalog,
    CommandCatalogRegistration,
    CommandGroupRegistration,
    CommandResolutionKind,
)
from astrbot.core.message.components import Mention, MentionAll, Plain, Reply
from astrbot.core.pipeline.turn_router import (
    LlmAccess,
    TurnRouteInput,
    llm_access_from_config,
    longest_prefix_match,
    public_root_token,
    route_turn,
    strip_inbound_flush_flags,
)
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.star_handler import EventType, StarHandlerMetadata


def _help_catalog() -> CommandCatalog:
    async def help_handler(self, event) -> None: ...

    metadata = StarHandlerMetadata(
        EventType.AdapterMessageEvent,
        "plugin.help",
        "help",
        "plugin.help",
        help_handler,
        [],
    )
    command_filter = CommandFilter("help")
    command_filter.init_handler_md(metadata)
    metadata.event_filters.append(command_filter)
    return CommandCatalog(
        [
            CommandCatalogRegistration(
                metadata.handler_full_name,
                metadata,
                command_filter.schema,
                (("help",),),
                command_filter,
            )
        ]
    )


def _llm_group_catalog() -> CommandCatalog:
    async def status(self, event) -> None: ...

    metadata = StarHandlerMetadata(
        EventType.AdapterMessageEvent,
        "builtin.llm_status",
        "status",
        "builtin",
        status,
        [],
        extras_configs={"sub_command": True},
    )
    command_filter = CommandFilter("status")
    command_filter.init_handler_md(metadata)
    metadata.event_filters.append(command_filter)
    return CommandCatalog(
        [
            CommandCatalogRegistration(
                metadata.handler_full_name,
                metadata,
                command_filter.schema,
                (("llm", "status"),),
                command_filter,
            )
        ],
        [CommandGroupRegistration((("llm",),), "builtin.llm")],
    )


def _input(
    text: str,
    *,
    private: bool = True,
    catalog: CommandCatalog | None = None,
    llm: LlmAccess | None = None,
    messages=None,
    command_prefixes: tuple[str, ...] = ("/",),
    **kwargs,
) -> TurnRouteInput:
    return TurnRouteInput(
        message_str=text,
        messages=tuple(messages or [Plain(text)]),
        is_private=private,
        command_prefixes=command_prefixes,
        llm_access=llm or LlmAccess(),
        catalog=catalog or _help_catalog(),
        self_id="bot",
        **kwargs,
    )


def test_longest_prefix_does_not_eat_chatgpt():
    assert longest_prefix_match("/chatgpt", ("/chat", "/")) == "/"
    assert longest_prefix_match("/chat foo", ("/chat", "/")) == "/chat"
    assert public_root_token("/chat", ("/",)) == "chat"
    assert public_root_token("chat", ("/",)) == "chat"
    assert public_root_token("/", ("/",)) == ""


def test_fullwidth_prefix_matches_halfwidth_config():
    assert longest_prefix_match("！你好", ("!",)) == "!"
    assert longest_prefix_match("／help", ("/",)) == "/"
    assert longest_prefix_match("～在吗", ("~",)) == "~"
    assert longest_prefix_match("ｗａｋｅ 你好", ("wake",)) == "wake"
    assert longest_prefix_match("！\u3000你好", ("!",)) == "!"
    assert longest_prefix_match("！你好", ("!",)) == "!"
    assert longest_prefix_match("！", ("!",)) == "!"
    assert longest_prefix_match("！好", ("!",)) == "!"
    assert longest_prefix_match("！hello", ("!",)) == "!"
    assert longest_prefix_match("ｗａｋｅｓ 你好", ("wake",)) is None
    assert public_root_token("／help", ("/",)) == "help"
    assert public_root_token("／\u3000help", ("/",)) == "help"
    assert public_root_token("／ｈｅｌｐ", ("/",)) == "help"
    assert public_root_token("ｈｅｌｐ", ("/",)) == "help"
    for whitespace in ("\n", "\r", "\t", "\xa0", "\u3000"):
        assert public_root_token(f"{whitespace}/help", ("/",)) == "help"
        assert public_root_token(f"/help{whitespace}", ("/",)) == "help"


def test_fullwidth_command_prefix_runs_help_command():
    result = route_turn(_input("／help", command_prefixes=("/",)))
    assert result.should_run_command is True
    assert result.should_run_llm is False
    assert result.message_str == "help"
    assert result.consumed_prefix == "／"
    assert result.resolution is not None


def test_registered_fullwidth_command_resolves_for_both_spellings():
    async def help_handler(self, event) -> None: ...

    metadata = StarHandlerMetadata(
        EventType.AdapterMessageEvent,
        "plugin.help",
        "ｈｅｌｐ",
        "plugin.help",
        help_handler,
        [],
    )
    command_filter = CommandFilter("ｈｅｌｐ")
    command_filter.init_handler_md(metadata)
    metadata.event_filters.append(command_filter)
    catalog = CommandCatalog(
        [
            CommandCatalogRegistration(
                metadata.handler_full_name,
                metadata,
                command_filter.schema,
                (("ｈｅｌｐ",),),
                command_filter,
            )
        ]
    )

    for text in ("/help", "/ｈｅｌｐ"):
        result = route_turn(_input(text, catalog=catalog))
        assert result.should_run_command is True
        assert result.message_str == "help"
        assert result.resolution is not None
        assert result.resolution.command_path == ("help",)
    assert catalog.resolve("ｈｅｌｐ").kind is CommandResolutionKind.MATCHED


def test_fullwidth_command_tokens_and_separators_resolve():
    result = route_turn(_input("／ｈｅｌｐ　ｆｏｏ", command_prefixes=("/",)))
    assert result.should_run_command is True
    assert result.should_run_llm is False
    assert result.message_str == "help ｆｏｏ"
    assert result.resolution is not None
    assert result.resolution.command_span is not None
    assert result.resolution.command_span.end == len("help")


def test_fullwidth_group_command_resolves_and_keeps_arguments():
    catalog = _llm_group_catalog()
    result = route_turn(_input("/llm　ｓｔａｔｕｓ　参数", catalog=catalog))
    assert result.should_run_command is True
    assert result.message_str == "llm status 参数"
    assert result.resolution is not None
    assert result.resolution.command_path == ("llm", "status")


def test_fullwidth_llm_prefix_strips_original_prefix_length():
    llm = LlmAccess(prefixes=("/",), private="prefix", group="prefix")
    result = route_turn(_input("／你好", llm=llm))
    assert result.should_run_llm is True
    assert result.route_kind == "ordinary"
    assert result.message_str == "你好"
    assert result.consumed_prefix == "／"
    assert result.wake_reasons == frozenset({"llm_prefix"})


def test_route_preserves_trailing_newline_for_command_validation():
    result = route_turn(_input("/help\n", command_prefixes=("/",)))
    assert result.message_str == "help\n"


def test_route_preserves_leading_and_trailing_newline_in_llm_prompt():
    llm = LlmAccess(prefixes=("/",), private="open", group="open")
    result = route_turn(_input("/\nhello\n", llm=llm))
    assert result.should_run_llm is True
    assert result.message_str == "\nhello\n"


def test_fullwidth_space_after_prefix_is_a_boundary():
    llm = LlmAccess(prefixes=("wake",), private="prefix", group="prefix")
    result = route_turn(_input("ｗａｋｅ\u3000在吗", llm=llm))
    assert result.should_run_llm is True
    assert result.message_str == "在吗"


def test_private_open_group_prefix_chat():
    llm = LlmAccess(prefixes=("/chat",), private="open", group="prefix")
    catalog = _llm_group_catalog()

    dm = route_turn(_input("今天天气", llm=llm, catalog=catalog))
    assert dm.should_run_llm is True
    assert dm.should_run_command is False
    assert dm.message_str == "今天天气"

    group_chat = route_turn(
        _input("/chat 今天天气", private=False, llm=llm, catalog=catalog)
    )
    assert group_chat.should_run_llm is True
    assert group_chat.message_str == "今天天气"

    group_plain = route_turn(
        _input("今天天气", private=False, llm=llm, catalog=catalog)
    )
    assert group_plain.should_run_llm is False
    assert group_plain.stop is True


def test_llm_status_is_command_and_chat_is_not():
    catalog = _llm_group_catalog()
    status = route_turn(_input("/llm status", catalog=catalog))
    assert status.should_run_command is True
    assert status.resolution is not None
    assert status.resolution.kind is CommandResolutionKind.MATCHED

    chat = route_turn(_input("/chat status", catalog=catalog))
    assert chat.should_run_command is False
    assert chat.should_run_llm is True


def test_group_prefix_still_matches_help():
    llm = LlmAccess(group="prefix")
    result = route_turn(_input("/help", private=False, llm=llm))
    assert result.should_run_command is True
    assert result.should_run_llm is False


def test_group_off_does_not_open_llm_from_chat_prefix():
    llm = LlmAccess(prefixes=("/chat",), group="off")
    result = route_turn(_input("/chat 今天天气", private=False, llm=llm))
    assert result.should_run_llm is False
    assert result.stop is True

    continued = route_turn(
        _input(
            "/chat 今天天气",
            private=False,
            llm=llm,
            has_open_window=True,
        )
    )
    assert continued.should_run_llm is True


def test_unknown_subcommand_never_falls_through():
    catalog = _llm_group_catalog()
    result = route_turn(_input("/llm 今天天气", catalog=catalog))
    assert result.should_run_llm is False
    assert result.should_run_command is False
    assert result.stop is True
    assert result.resolution is not None
    assert result.resolution.kind is CommandResolutionKind.UNKNOWN_SUBCOMMAND


def test_notice_is_passthrough():
    result = route_turn(_input("poke", is_notice_or_request=True))
    assert result.route_kind == "passthrough"
    assert result.should_run_command is False
    assert result.should_run_llm is False
    assert result.stop is False


def test_forged_flush_flags_are_stripped():
    extras = {
        "turn_flush": True,
        "turn_continuation": True,
        "route_kind": "turn_flush",
        "_turn_flush_token": "forged",
        "keep": 1,
    }
    strip_inbound_flush_flags(extras)
    assert extras == {"keep": 1}


def test_manager_flush_is_trusted():
    result = route_turn(_input("hello", is_manager_flush=True))
    assert result.route_kind == "turn_flush"
    assert result.should_run_llm is True
    assert result.stop is False


def test_group_at_other_blocks_prefix_and_command():
    result = route_turn(
        _input(
            "/help",
            private=False,
            messages=[Mention(target="other"), Plain("/help")],
        )
    )
    assert result.should_run_command is False
    assert result.should_run_llm is False
    assert result.stop is True


def test_mention_target_all_is_not_everyone_and_blocks_command():
    result = route_turn(
        _input(
            "/help",
            private=False,
            messages=[Mention(target="all"), Plain("/help")],
        )
    )
    assert result.should_run_command is False
    assert result.should_run_llm is False
    assert result.stop is True


def test_mention_all_first_does_not_block_command():
    result = route_turn(
        _input(
            "/help",
            private=False,
            messages=[MentionAll(), Plain("/help")],
        )
    )
    assert result.should_run_command is True
    assert result.should_run_llm is False
    assert result.stop is False


def test_default_private_hello_does_not_run_llm():
    result = route_turn(_input("hello"))
    assert result.should_run_llm is False
    assert result.should_run_command is False
    assert result.stop is True


def test_private_unmatched_prefix_runs_llm():
    result = route_turn(_input("/hello"))
    assert result.should_run_llm is True
    assert result.should_run_command is False
    assert result.message_str == "hello"
    assert "llm_prefix" in result.wake_reasons


def test_bare_command_prefix_does_not_run_llm():
    result = route_turn(_input("/"))
    assert result.should_run_llm is False
    assert result.should_run_command is False
    assert result.stop is True


def test_bare_group_command_prefix_does_not_run_llm():
    result = route_turn(_input("/", private=False))
    assert result.should_run_llm is False
    assert result.stop is True


def test_bare_llm_prefix_without_payload_does_not_run_llm():
    result = route_turn(_input("#", llm=LlmAccess(prefixes=("#",))))
    assert result.should_run_llm is False
    assert result.stop is True


def test_group_mention_all_does_not_admit_plain():
    result = route_turn(
        _input(
            "hello",
            private=False,
            messages=[MentionAll(), Plain("hello")],
        )
    )
    assert result.should_run_llm is False
    assert result.stop is True


def test_legacy_group_mention_config_falls_back_to_prefix():
    policy = llm_access_from_config({"llm_access": {"group": "mention"}})
    assert policy.group == "prefix"
    also_legacy = llm_access_from_config({"llm_access": {"group": "prefix_or_mention"}})
    assert also_legacy.group == "prefix"


def test_explicit_surface_admits_group_plain():
    result = route_turn(_input("hello", private=False, explicit_surface=True))
    assert result.should_run_llm is True
    assert "explicit_surface" in result.wake_reasons


def test_open_window_admits_when_group_off():
    result = route_turn(
        _input("hello", private=False, llm=LlmAccess(group="off"), has_open_window=True)
    )
    assert result.should_run_llm is True
    assert "turn_continuation" in result.wake_reasons


def test_reply_to_bot_admits_group_even_when_off():
    result = route_turn(
        _input(
            "hello",
            private=False,
            llm=LlmAccess(group="off", reply_to_bot=True),
            messages=[Reply(id="1", sender_id="bot"), Plain("hello")],
        )
    )
    assert result.should_run_llm is True
    assert "reply_to_bot" in result.wake_reasons


def test_explicit_surface_webchat_hello_runs_llm():
    result = route_turn(_input("hello", explicit_surface=True))
    assert result.should_run_llm is True
    assert result.should_run_command is False
    assert result.message_str == "hello"


def test_explicit_surface_webchat_help_is_command():
    result = route_turn(_input("/help", explicit_surface=True))
    assert result.should_run_command is True
    assert result.should_run_llm is False


def test_explicit_surface_does_not_admit_when_group_off():
    result = route_turn(
        _input(
            "hello",
            private=False,
            llm=LlmAccess(group="off"),
            explicit_surface=True,
        )
    )
    assert result.should_run_llm is False
    assert result.stop is True


def test_explicit_surface_does_not_admit_when_private_off():
    result = route_turn(
        _input("hello", llm=LlmAccess(private="off"), explicit_surface=True)
    )
    assert result.should_run_llm is False
    assert result.stop is True


def test_explicit_surface_off_still_continues_open_window():
    result = route_turn(
        _input(
            "hello",
            private=False,
            llm=LlmAccess(group="off"),
            explicit_surface=True,
            has_open_window=True,
        )
    )
    assert result.should_run_llm is True
    assert "turn_continuation" in result.wake_reasons
