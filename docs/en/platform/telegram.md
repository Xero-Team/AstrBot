# Connecting to Telegram

## Supported Message Types

| Message Type | Receive Support | Send Support | Notes                                                                  |
| ------------ | --------------- | ------------ | ---------------------------------------------------------------------- |
| Text         | Yes             | Yes          |                                                                        |
| Image        | Yes             | Yes          |                                                                        |
| Animation    | Yes             | Yes          | GIF/animation media is sent individually.                              |
| Voice        | Yes             | Yes          |                                                                        |
| Video        | Yes             | Yes          |                                                                        |
| File         | Yes             | Yes          |                                                                        |
| Location     | Yes             | Yes          | Venues keep their title and address and are sent with `send_venue`.    |
| Dice         | Yes             | Yes          | Telegram `dice` messages map to the platform-neutral `Dice` component. |

Proactive message push: Supported.

## Interactive Buttons

Plugins can send Telegram inline keyboards through `self.context.telegram`.
Each button has a short logical value; AstrBot keeps the transport token
private and accepts a callback only once, before its bounded TTL expires. The
callback is bound to the originating bot, target chat/topic, and message, with
optional user-ID or Telegram-role restrictions. Invalid, expired, replayed, or
unauthorized callbacks are acknowledged safely and never enter the pipeline.
Successful sends return a delivery receipt with `message_ids`.

```python
from astrbot.api.event import AstrMessageEvent, filter


@filter.telegram_callback("confirm")
async def confirm(self, event: AstrMessageEvent):
    callback = self.context.telegram.event(event)
    if callback is not None:
        self.log.info("confirmed by %s", callback.user_id)


async def ask(self, event: AstrMessageEvent):
    client = self.context.telegram.for_event(event)
    if client is not None:
        await client.messages.send_interactive(
            text="Continue?",
            buttons=[[{"text": "Yes", "value": "confirm"}]],
        )
```

The sending event's actor is the default allowed user. Pass `allowed_user_ids`
or `allowed_roles` to change that policy. Button values and labels are limited
to Telegram's 64-byte interaction limits.

A button carries exactly one of `value` or `url`. URL buttons accept `http`,
`https`, and `tg` targets, are rendered as Telegram inline URL buttons, and do
not allocate callback tokens or bindings. Callback handlers can display an
alert through `client.callbacks.answer("Heads up", show_alert=True)`.

Portable `ActionRow` and `Button` components are also rendered as Telegram
inline keyboards. Callback buttons use the platform-neutral opaque token and
are handled by `@filter.button_action(...)` through
`event.get_button_interaction()`, while URL buttons open their link directly.
When an action row is attached to a multi-part reply, the inline keyboard stays
on the last message that is actually sent. An expired portable callback is
acknowledged with an alert containing the bilingual expiry notice and is not
delivered to plugin handlers. The Telegram-specific `self.context.telegram`
flow above keeps its one-shot token, TTL, replay protection, and per-user or
per-role checks; both callback kinds share the same `callback_query` handler.

## Update Ingestion

Whenever polling starts or its client is rebuilt, AstrBot explicitly subscribes to `message`, `channel_post`, `business_message`, and `callback_query`. It does not inherit a subscription left on Telegram's servers.

| Telegram Update field                                              | Handling                                                                                                                                                                                                        |
| ------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `message`                                                          | Ingest private, group, and topic messages using the content types above and the existing album handling.                                                                                                        |
| `channel_post`                                                     | Ingest as a group message, preserving the channel and topic route. Use `sender_chat` as the sender instead of an anonymous sender's compatibility user. Group access rules still decide whether to run the LLM. |
| `business_message`                                                 | Ingest incoming customer messages in private chats with a `business_connection_id`. Ignore account-owner sends, outgoing bot messages marked with `sender_business_bot`, and incomplete routes.                 |
| `callback_query`                                                   | Validate AstrBot's one-shot interaction token, acknowledge the query promptly, and deliver an authenticated normalized callback event to matching plugin handlers.                                              |
| `edited_message`, `edited_channel_post`, `edited_business_message` | Do not subscribe, create a new message event, or change stored context. Send a new message to run a command or agent again.                                                                                     |
| `guest_message`                                                    | Not ingested. Guest Bot messages require the dedicated `answerGuestQuery` / `InlineQueryResult` reply protocol and cannot be answered through ordinary chat sends.                                              |
| Other updates                                                      | Not subscribed to or converted into chat messages. This includes member changes, reactions, polls, payments, Business connection changes and deletion notices, boosts, and managed bot updates.                 |

The handler accepts only the three supported message variants even if unacknowledged updates from an older subscription still arrive. Each adapter retains the latest 4096 admitted Update IDs, so repeated delivery does not execute a command or agent again while its ID remains cached. The cache survives polling-client rebuilds but is not persisted across process restarts. Edited updates are always ignored.

On an adapter instance's first polling start, AstrBot drops unacknowledged pending updates on Telegram's servers so offline history is not flushed into the pipeline and the per-session rate limiter. After an in-process client rebuild, later polling keeps updates from that gap. Pending updates after a process restart are still dropped and are not replayed.

### Business Sessions and Replies

A Business chat is independent of an ordinary Bot chat with the same chat ID. AstrBot uses `business:<percent-encoded connection ID>:<chat_id>` as its Business route, appending `#<message_thread_id>` for topics. Save the complete session target for proactive sends: the connection, chat, and topic are restored, and albums are isolated by that route too.

Text, media, typing status, and streaming edits carry the original `business_connection_id`. Business private chats stream by sending and editing messages because `sendMessageDraft` cannot address a Business connection. Message reactions are likewise skipped because their API cannot carry that identity. Replies and proactive sends remain subject to Telegram's connection permissions and requirement for an incoming message within the last 24 hours.

## 1. Create a Telegram Bot

First, open Telegram and search for `BotFather`. Click `Start`, then send `/newbot` and follow the prompts to enter your bot's name and username.

After successful creation, `BotFather` will provide you with a `token`. Please keep it secure.

If you need to use the bot in group chats, you must disable the bot's [Privacy mode](https://core.telegram.org/bots/features#privacy-mode). Send the `/setprivacy` command to `BotFather`, select your bot, and then choose `Disable`.

## 2. Configure AstrBot

1. Enter the AstrBot admin panel
2. Click `Bots` in the left sidebar
3. In the interface on the right, click `+ Create Bot`
4. Select `telegram`

Fill in the configuration fields that appear:

- ID: Enter any value to distinguish between different messaging platform instances.
- Enable: Check this option.
- Bot Token: Your Telegram bot's `token`.

Please ensure your network environment can access Telegram. You may need to configure a proxy under `Settings -> Network -> Proxy & Dependency Sources -> HTTP Proxy`.

## Native Command Menu

When Telegram command registration is enabled, AstrBot synchronizes enabled built-in and extension-plugin root commands, root groups, and root aliases to Telegram's native command menu; entries that violate Telegram's naming constraints are skipped. Telegram accepts at most 100 menu entries, so AstrBot prioritizes primary commands before aliases and sorts each group by name, then logs how many local entries were omitted. Telegram menus do not support subcommands or named parameters, so selecting a group such as `/prompt`, `/provider`, or `/plugin` still leaves its subcommand and arguments to Orbit Command Syntax.

Plugin load, unload, reload, enable, and disable operations immediately request a menu refresh, as do command enablement, rename, and alias changes from Dashboard. Non-empty replacements are written directly so a failed request does not clear the existing menu; an empty command set clears stale commands. The periodic refresh always reconciles the selected menu, including after network failures or external changes to the Telegram menu.

## Mentions

Text and media captions preserve emoji, whitespace, and other users' mentions. Mentions of this bot become mention components and are removed from the plain text, including repeated mentions. Invalid entity ranges are ignored without deleting text. Mentions alone do not enable group LLM replies; the configured group access, reply-to-bot, and continuation rules still apply. Telegram `text_mention` entities retain numeric user IDs and UTF-16 offsets. Voice and animation captions and media metadata are preserved. Outbound numeric mentions use `tg://user?id=` links; Telegram has no Bot API token that notifies every group member, so `MentionAll` is ignored for delivery.

## Replies and Media Captions

Outbound replies use Telegram reply parameters with
`allow_sending_without_reply`, so deleting the original message no longer
fails delivery; non-numeric reply IDs are ignored. Media captions are capped at
Telegram's 1024-character limit: the truncated caption is sent with the media
and any remainder follows immediately as plain text messages.

## Media Albums

Telegram media albums are collected independently of the native command menu. Disabling command registration or periodic menu refresh does not disable album delivery. AstrBot waits briefly after each album item to collect the rest of the album, but always starts processing at the configured maximum collection deadline even if more items continue to arrive.

To keep the adapter responsive, an instance accepts at most 128 collecting or processing albums at once and at most 10 distinct items in each album. New albums or extra items over those limits are discarded. Processing is limited to 60 seconds; incomplete albums are also discarded when the Telegram adapter restarts or stops. These are internal safety limits, not Dashboard settings.

When sending 2–10 compatible images, videos, and files, AstrBot uses one
ordered media group and places a caption on its first item. GIFs and animations
never join an album; chains containing them fall back to ordered individual
sends, and a failed media-group request falls back from the failed chunk while
keeping any already-sent albums. Captions longer than Telegram's media limit
are truncated and their overflow is sent afterward as ordered text. Location,
venue, and dice components are supported; contact, poll, paid-media, and
live-photo objects remain unsupported until a platform-neutral consumer
contract exists.

## Streaming Output

The Telegram platform supports streaming output. Enable the "Streaming Output" switch under **Config -> select a profile -> AI -> Common Settings**.

### Private Chat Streaming

In ordinary Bot private chats, AstrBot uses the `sendMessageDraft` API (added in Telegram Bot API v9.3) for streaming output. This displays a "typing" draft preview animation in the chat interface, creating a more natural "typewriter" effect. It avoids issues with the traditional approach such as message flickering, push notification interference, and API edit frequency limits.

### Group Chat Streaming

In group chats, since the `sendMessageDraft` API only supports private chats, AstrBot automatically falls back to the traditional `send_message` + `edit_message_text` approach. Responses longer than Telegram's 4096-character text limit are finalized and sent as ordered messages. If a segment submission fails, AstrBot stops sending and records the accepted prefix, failed fragment, and any remaining buffered text in the delivery receipt. Buffered text is not automatically retried. If the optional Markdown formatting step fails, the accepted plain-text segment remains available and streaming continues.

All Telegram outbound requests share an adapter-owned limiter. `telegram_delivery_global_interval` sets the bot-wide interval and `telegram_delivery_chat_interval` sets the per-chat interval. Drafts, edits, typing actions, and reactions honor `RetryAfter` and transient network errors within `telegram_delivery_retry_budget`, retrying at most `telegram_delivery_max_retries` times. An edit retried after a timeout that Telegram rejects as "message is not modified" is treated as accepted and streaming continues. Ordinary messages and media are never retried automatically because a timeout can leave a duplicate message. Superseded draft and streaming preview work is coalesced, and limiter waits remain cancellation-aware.

## Topic Sessions and Routing

When Telegram private-chat topics are enabled, each topic in the same private chat uses an independent AstrBot session. A regular private chat still uses its chat ID; a topic session uses `<chat_id>#<message_thread_id>` as its internal route identity, so replies, proactive messages, typing status, and streaming output return to the originating topic. Proactive sends also preserve the topic when given the complete stored target for that session.

Telegram group topics remain isolated by topic. A group's General topic keeps the parent-group route, and AstrBot does not pass General topic thread `1` explicitly to the Telegram API. A private General topic keeps a distinct logical session identity but likewise omits explicit thread `1` from API calls.

:::warning
`sendMessageDraft` requires `python-telegram-bot>=22.6`.
:::
