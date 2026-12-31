# AstrBot Configuration Reference

AstrBot configuration evolves with Providers, platform adapters, and Agent capabilities. This page documents the current stable groups, defaults, and operational boundaries instead of maintaining a hand-copied “complete default configuration.”

The authoritative code is:

- defaults: `DEFAULT_CONFIG` in `astrbot/core/config/default.py`;
- WebUI field metadata: `CONFIG_METADATA_3` and `CONFIG_METADATA_3_SYSTEM` in the same file;
- loading, integrity checks, and password migration: `astrbot/core/config/astrbot_config.py`.

## File locations and loading behavior

The default profile is stored at `data/cmd_config.json` under the runtime root. With `ASTRBOT_ROOT` set, it becomes `$ASTRBOT_ROOT/data/cmd_config.json`.

Additional profiles created in the WebUI are stored as `data/config/abconf_<uuid>.json`. Profile-to-message-session bindings are maintained by the configuration manager; do not move a binding by renaming files.

The files are parsed with Python's standard JSON parser and must therefore be **strict JSON**:

- use `true` and `false` for booleans;
- do not add comments;
- do not use trailing commas;
- quote keys and strings with double quotes.

At startup, AstrBot recursively inserts missing current defaults, fixes key order, and removes unknown keys that are not present in the current default structure. Adding an unsupported field manually does not extend the configuration model.

> [!TIP]
> Prefer the WebUI: profile settings are under **Config**, model and Provider records under **Providers**, adapter instances under **Platforms**, and process-wide settings are grouped under **Settings**. If you edit JSON directly, keep a copy and restart AstrBot afterward.

## Top-level structure

| Key                                               | Purpose                                                                                                                                                                                                                                                         |
| ------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `platform_settings`                               | Cross-platform receive, send, rate-limit, and segmented-reply behavior.                                                                                                                                                                                         |
| `provider_sources`                                | Provider endpoints and credentials, maintained by the Providers page.                                                                                                                                                                                           |
| `provider`                                        | Concrete chat, STT, TTS, embedding, rerank, and other model instances.                                                                                                                                                                                          |
| `agent_runner`                                    | Agent Runner type and inline configuration for this profile.                                                                                                                                                                                                    |
| `provider_settings`                               | Shared AI switch, retrieval, streaming, and Computer Use behavior for this profile.                                                                                                                                                                             |
| `subagent_orchestrator`                           | SubAgent handoff orchestration.                                                                                                                                                                                                                                 |
| `provider_stt_settings` / `provider_tts_settings` | Default speech-to-text and text-to-speech models and switches.                                                                                                                                                                                                  |
| `provider_ltm_settings`                           | [Group chat context awareness](../use/group-chat-context) (in-memory group context, image captions, persisted group history). The JSON key is still historical; it is not the Alkaid long-term-memory switch. Random group proactive replies have been removed. |
| `content_safety`                                  | Built-in keyword checks and optional external content-safety checks.                                                                                                                                                                                            |
| `dashboard`                                       | WebUI listening, authentication, rate limiting, and TLS; Dashboard account identity and authoritative TOTP state live in its database.                                                                                                                          |
| `platform` / `platform_specific`                  | Adapter instances and platform-specific behavior for Lark, Telegram, Discord, and others.                                                                                                                                                                       |
| `command_prefixes`                                | Command framing prefixes; default `["/"]`.                                                                                                                                                                                                                      |
| `llm_access`                                      | Per-profile LLM access policy for direct and group messages; defaults to `private=prefix`, `group=prefix`, `prefixes=["/"]`.                                                                                                                                    |
| `admission`                                       | Unlisted session and sender policy; defaults `unlisted_sessions=allow` and `unlisted_senders=allow`.                                                                                                                                                            |
| `permission_rules`                                | Sender-scoped tool/MCP, sliding-window rate-limit, and scheduled-task quota rules; defaults to `[]` and only narrows authority. See [Authorization](../use/authorization#per-sender-permission-rules).                                                          |
| `inbound_coalesce`                                | Optional bounded merging of consecutive private-message LLM fragments; disabled by default.                                                                                                                                                                     |
| Other top-level keys                              | Administrators, T2I, proxy, logging, timezone, plugins, knowledge base, Trace, and metrics.                                                                                                                                                                     |

Object layouts inside `provider_sources`, `provider`, and `platform` come from the currently registered type templates. Do not copy old objects from documentation. Create them in the WebUI and inspect the saved result if necessary. A model references its source through `provider_source_id`; use the WebUI when renaming or deleting a source so references are updated together. Chat provider sources support the advanced `streaming_request` boolean option (default `true`), which controls whether AstrBot calls the upstream provider through its streaming API independently of `provider_settings.streaming_response`. Set it to `false` for relays that reject streaming or return broken SSE tool calls. Gemini provider sources with `gm_resp_image_modal` enabled use non-streaming upstream requests.

Unknown keys, including any legacy `config_version`, are removed at load time. On first load a config without `schema_revision` runs the `astrbot/core/config/migrations/` steps: flat legacy keys (`log_level`, `t2i_word_threshold`, `kb_names`, and so on) move into their `log` / `trace` / `t2i` / `knowledge_base` groups, keeping the user's values, and the document records `schema_revision`. Unknown keys are still dropped. A breaking change that the steps cannot read still means deleting `data/cmd_config.json` (and any `data/config/abconf_*.json`) and reconfiguring. See [Persistence Upgrade and Migration](./persistence-upgrades).

## Inbound routing

User-facing steps are in [When the bot replies in groups](../use/group-wake). `command_prefixes` and `llm_access` are read from the configuration profile selected for the event. `command_prefixes` only frames command headers; it is never combined with an LLM prefix. Each `llm_access.prefixes` entry is the complete string users type, uses token-boundary matching, and follows longest-match semantics. Non-empty LLM prefixes reserve their first command-root token in the same profile, so a prefix that conflicts with an enabled command is rejected by the Dashboard.

| Key                                  | Values                    | Meaning                                                                                                                            |
| ------------------------------------ | ------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `llm_access.private`                 | `open` / `prefix` / `off` | Default `prefix`. Direct messages always pass, require an LLM prefix, or never open a new LLM turn. A continuation may still pass. |
| `llm_access.group`                   | `open` / `prefix` / `off` | Base gate for group LLM access. Mentions are not a gate; saved `mention` / `prefix_or_mention` fall back to `prefix` at runtime.   |
| `llm_access.reply_to_bot`            | `true` / `false`          | Adds replying to the bot as an explicit OR condition for group LLM access.                                                         |
| `inbound_coalesce.enable`            | `true` / `false`          | Enables the bounded turn window; disabled by default. The current implementation coalesces private messages only.                  |
| `inbound_coalesce.wait_seconds`      | Number                    | Quiet-period delay before a buffered turn is flushed.                                                                              |
| `inbound_coalesce.max_total_seconds` | Number                    | Maximum lifetime of a buffered turn, regardless of new fragments.                                                                  |
| `inbound_coalesce.max_typing_wait`   | Number                    | Guard that resumes a paused turn when a typing-stop notice is lost.                                                                |

Routing checks commands before LLM access. A matched command wins; a bare command group emits help; an unknown subcommand emits the Orbit diagnostic and never falls through to the LLM. Otherwise the event either passes the LLM gate or is dropped. Notices and requests are passthrough events. When coalescing is enabled, later private fragments continue an open turn without repeating the LLM prefix, while a command discards the buffered turn. NapCat `input_status` notices stay out of the message pipeline and only pause or resume the turn window.

Unwritten `session_enabled` / `llm_enabled` / `tts_enabled` overlays default off for IM groups and DMs, and on for Dashboard WebChat. A disabled session only passes `/bot status` and `/bot enable`; enable the session before `/llm enable`.

Unlisted sessions are controlled by top-level `admission.unlisted_sessions`, default `allow`. `deny` admits groups or DMs that already have an overlay on the canonical session key. Unlisted senders are controlled by `admission.unlisted_senders`, also default `allow`. `deny` admits only IM subjects that already have a `blocked` or `llm_enabled` overlay. Write those overlays with `/user block`, `/user unblock`, `/user llm on|off`, or the Sender target on Dashboard [custom rules](../use/custom-rules). WebChat, OneBot `notice` / `request`, and senders with `provider.manage` on the current instance skip this gate. `id_whitelist`, `enable_id_white_list`, and `wl_ignore_admin_*` are gone and are not converted on upgrade.

## `platform_settings`

| Key                                       | Default                                | Meaning                                                                                                                                                |
| ----------------------------------------- | -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `unique_session`                          | `false`                                | Split separate sessions for members inside a group.                                                                                                    |
| `group_sender_concurrency`                | `false`                                | Experimental. Different group senders may generate in parallel; a whole turn still sends one-at-a-time per group. Ignored when `unique_session` is on. |
| `rate_limit`                              | `60` seconds / `30` messages / `stall` | Wait (`stall`) or discard (`discard`) when the limit is exceeded.                                                                                      |
| `reply_prefix`                            | `""`                                   | Prefix added to replies.                                                                                                                               |
| `reply_with_mention` / `reply_with_quote` | `false`                                | Mention the sender or quote the source message when supported by the adapter.                                                                          |
| `forward_threshold`                       | `1500`                                 | Long-reply forwarding threshold for the OneBot `aiocqhttp` adapter; support on other platforms depends on the adapter.                                 |
| `segmented_reply`                         | See current defaults                   | Non-streaming segmentation, timing, and cleanup rules.                                                                                                 |
| `path_mapping`                            | `[]`                                   | Map paths from a platform container into paths AstrBot can read, using `source:target`. This is still used by the receive/respond pipeline.            |
| `ignore_bot_self_message`                 | `false`                                | Ignore the bot's own messages. `ignore_at_all` is still persisted, but it is not an LLM gate.                                                          |

When `unique_session` is enabled, the setting also rewrites the session identifier of group messages, but **only on supported platforms** (unsupported ones are left unchanged): `session_id` becomes a platform-specific composite ID (for example, `sender ID_group ID` on QQ variants including `aiocqhttp`, `napcat`, `qq_official`, and `qq_official_webhook`, Slack, DingTalk, and Matrix; `sender ID%group ID` on Lark; `session ID_sender ID` on Misskey), and `unified_msg_origin` changes along with it. Plugins that store or query data per group should use `event.get_group_id()` to get the raw group ID; see [Handling Message Events](./star/guides/listen-message-event).

Example path mapping:

```json
{
  "platform_settings": {
    "path_mapping": [
      "/app/.config/QQ:/var/lib/docker/volumes/napcat_data/_data"
    ]
  }
}
```

This is a partial illustration and must not replace the complete file. Because Windows drive letters contain a colon, configure mappings in the WebUI and validate them against real platform events.

## `agent_runner`

This is the profile AI execution object: `{ "runner_type": "local"|"dify"|"coze"|"dashscope"|"deerflow", "config": {...} }`. Chat model, Prompt, compression, and step caps live here. Do not put them back under `provider_settings`.

### Model selection and retries

- `agent_runner.config.model.provider_id` selects the local Agent's default chat model.
- `agent_runner.config.model.fallback_provider_ids` lists chat-model IDs tried in order after the primary model fails.
- `agent_runner.config.model.request_max_retries` is the per-model maximum retry count and defaults to `5`. Fallback and retries are separate layers.

### Prompt

- Local and third-party runners: `agent_runner.config.prompt_id`.
- Safety mode: `agent_runner.config.safety_mode`.

See [Prompts](../use/prompt) for selection priority and permission semantics.

### Context compression

These fields live under `agent_runner.config.compression`:

| Key                   | Default                         | Meaning                                                                       |
| --------------------- | ------------------------------- | ----------------------------------------------------------------------------- |
| `keep_recent_ratio`   | `0.15`                          | Exact recent-context token ratio, clamped to `0`–`0.3`.                       |
| `provider_id`         | `""`                            | Empty means the chat model active for the current session.                    |
| `instruction`         | Built-in five-point instruction | Summary prompt.                                                               |
| `fallback_max_tokens` | Runtime default `128000`        | Fallback window when neither model config nor built-in metadata supplies one. |

Configuration schema revision 9 removes the retired `max_turns`, `trim_turns`, and
`overflow_strategy` keys from saved `agent_runner.config.compression` objects while
preserving the remaining compression settings. Revision 10 removes the retired
Gemini 2.x `gm_thinking_config.budget` key from saved provider entries while
preserving `gm_thinking_config.level`. Revision 11 replaces a missing or invalid
`dashboard.max_content_length_mb` with the default `512` MB. Revision 12 materializes
`enable_prompt_cache_key` on saved OpenAI-compatible provider entries: `true`
for the official OpenAI source and `false` for other compatible sources.
Revision 13 materializes
`provider_settings.tool_history_policy.compress_old_turns` (default `false`),
`keep_recent_turns` (default `3`), and `compress_batch_size` (default `5`) on
saved documents to match the runtime defaults. Revision 14 materializes
`enable` (default `false`), `hour` (default `3`), and `threshold_ratio` (default
`0.8`) under `agent_runner.config.upkeep.night_compact` for saved local runners.
Revision 15 materializes `agent_runner.config.misc.tool_search_threshold`
(default `25`), `tool_search_max_results` (default `5`), and
`tool_search_auto_load_builtin` (default `true`) for saved local runners.
Revision 16 adds an empty `permission_rules` list to saved configurations while
preserving existing rules.

See [Automatic Context Compression](../use/context-compress) for the full behavior.

### Steps, tools, and proxy

- `agent_runner.runner_type` selects the built-in `local` Agent or Dify, Coze, DashScope, or DeerFlow. Third-party keys and app IDs live in `agent_runner.config`.
- `agent_runner.config.misc.max_steps` is the local Agent step cap, default `128`, and also applies to current SubAgent executions.
- `agent_runner.config.max_steps` is the third-party runner step cap, default `128`.
- `agent_runner.config.misc.tool_call_timeout` is the per-tool timeout in seconds, default `120`. A local tool that outlives it keeps running as a chat-scoped tool task; the model gets a reminder instead of a result and uses `astrbot_tool_task` to wait for the result, check its status, or cancel it. A finished task nobody waits for is reported back to the chat through the background task wake path.
- `agent_runner.config.misc.tool_schema_mode` uses `full` schemas or the lighter two-stage `skills_like` mode. `skills_like` hides parameters; it does not shrink the tool catalog.
- `agent_runner.config.misc.tool_search_threshold` is the deferred tool discovery threshold, default `25`. Only in `full` mode, when one request assembles more active tools than this, the model receives just core tools plus the `tool_search` discovery tool and unlocks the rest on demand. Set `0` to disable deferred discovery. Handoff tools always stay loaded; MCP, plugin, and session tools are deferred by default.
- `agent_runner.config.misc.tool_search_max_results` caps how many deferred tools one `tool_search` call returns and unlocks, default `5`.
- `agent_runner.config.misc.tool_search_auto_load_builtin` keeps builtin tools always loaded while deferred discovery is active, default `true`; turning it off defers builtin tools too. Discovery state lives outside message history for the run, so context compaction cannot lose unlocked tools; execution still goes through the shared authorization decision and discovery never widens the request's tool catalog.
- `agent_runner.config.misc.sanitize_context_by_modalities` removes unsupported modalities and tool structures according to the current model, changing the history seen by that model.
- `agent_runner.config.misc.follow_up_mode` selects how a message received during generation is handled. `steer` (default) folds it into the active turn; `queue` waits for the active turn to finish and processes it as a new turn. Queue mode admits at most 32 waiting turns per session; later messages are skipped with a debug log.
- `agent_runner.config.proxy_mode` / `proxy_url` control third-party outbound proxies: `inherit` follows the global proxy, `direct` connects without environment proxies, and `custom` uses only `proxy_url`.
- `agent_runner.config.upkeep.night_compact.enable` / `hour` / `threshold_ratio` configure nightly idle conversation compaction; it is off by default, the hour defaults to `3`, and the context threshold defaults to `0.8`. See [Automatic Context Compression](../use/context-compress).

## `provider_settings`

### Provider selection and retries

- `enable` enables AI Provider processing and defaults to `true`.
- `provider_pool` limits Providers available to this profile; `["*"]` means all.
- `default_image_caption_provider_id` and `image_caption_prompt` caption images in the current main-agent request and quoted messages. They are not affected by group-history caption limits.
- `provider_ltm_settings.image_caption_*` applies only to [group chat context awareness](../use/group-chat-context) history captions. `image_caption_prompt` defaults to empty and falls back to `provider_settings.image_caption_prompt`; clearing it restores the fallback. `image_caption_scope` is `all`, `allowlist`, or `denylist`; `image_caption_groups` accepts full UMOs only; `image_caption_min_interval` and `image_caption_max_concurrency` bound interval and global concurrency. `image_caption_cache_ttl` defaults to `0` (off) and is scoped by UMO plus content id. `image_caption_lazy` defaults to off.
- Group-chat JSON cards enter group context and are used as a `[Shared Card]` summary when an ordinary LLM request has no text prompt.

API keys are sensitive configuration. Never commit a real `cmd_config.json`, screenshots, logs, or backups. Logs and Trace data can also contain Provider IDs, request errors, and tool output.

### Prompt, prompts, and sessions

- `prompt_pool` limits selectable Prompts; `["*"]` means all.
- `prompt_prefix` is the user-prompt template. Placeholders use logic-free `{{name}}` syntax, not Jinja2. The only allowed key is `prompt`. If the template contains `{{prompt}}`, that slot is replaced with the user input; if it does not, the prefix is prepended. Prompt `system_prompt` and workspace `EXTRA_PROMPT.md` are not templates.
- Built-in LLM templates use the same `{{name}}` syntax. Cron wake allows `cron_job`; background-task wake allows `background_task_result`; tool-loop notices allow `tool_names`, `tool_name`, `streak`, `overflow_path`, and `read_tool_hint`. Unknown `{{name}}` tokens stay literal, and substitution values are not scanned again.
- `identifier` and `group_name_display` append a persistent user `<system_reminder>` with user identity or group name after this turn's last user message.
- `datetime_system_prompt` appends a temporary current-time `<system_reminder>` after this turn's last user message. It is not saved to conversation history and is not written into the system prompt.

The default Prompt ID is configured on `agent_runner`. See [Prompts](../use/prompt) for selection priority.

### Tool display

- `show_tool_use_status` / `show_tool_call_result` expose tool state and a result preview to users.
- `buffer_intermediate_messages` combines intermediate text during non-streaming multi-step runs.
- `proactive_capability.add_cron_tools` exposes proactive/Cron tools to the local Agent.

### Streaming

- `streaming_response` enables streaming reply delivery. Defaults to `false`. This only controls how AstrBot delivers replies to the platform, independently of upstream `provider_sources.streaming_request`.
- `unsupported_streaming_strategy` uses `realtime_segmenting` on platforms without native streaming or `turn_off` to disable streaming for that response.
- Session `/flow enable|disable|unset|status` can override the global value. Priority is `event.extra["enable_streaming"]` > session override > `provider_settings.streaming_response`. The effective value is pinned when a request starts.

The old `provider_settings.streaming_segmented` field has been removed. Do not add it back.

### Computer Use and local isolation

- `computer_use_runtime` is `none` or `local` and defaults to `none`. Legacy `sandbox` values and unknown runtimes are treated as `none`; the retired `provider_settings.sandbox` block is removed.
- `computer_use_require_admin` is no longer a runtime authorization switch. Computer capabilities use unified actions such as `tool.local_exec`, `tool.python_exec`, `tool.file_read`, and `tool.file_write`. `tool.computer_use` is reserved for third-party computer-use tools; no built-in tool currently declares it. WebChat still requires step-up for instance tools; IM skips step-up when the sender is bound as `instance_operator` on that config.
  Local mode operates directly on the AstrBot host and belongs only in a trusted environment. Local process isolation requires bubblewrap on Linux or Seatbelt on macOS; when it is unavailable, restricted execution fails closed. Continue to restrict administrators, Prompt tools, and external network access.
- `computer_use_local_permissions.<role>` stores the nested policy keys `allow_execution`, `filesystem_scope`, `network`, `filesystem`, and `unix_sockets`. The network object uses `mode` (`off`, `allowlist`, `unrestricted`), `allowed_domains`, `denied_domains`, `allow_private_network`, and `allow_loopback`. The filesystem object uses `deny_read` and `deny_write`; the socket object uses `mode` (`deny`, `allow_all`) and macOS-only literal `allowed_paths`.
- Configuration schema revision 6 replaces the flat `allow_network` key. Runtime code does not read the old key. A legacy `true` value becomes `unrestricted` with both address flags enabled; `false` or missing becomes `off`. Execution and scope values are preserved. Fresh restricted policies keep both address flags off.
- Native execution is exactly `filesystem_scope=host`, network mode `unrestricted`, both address flags enabled, no filesystem deny rules, and socket mode `allow_all`. Everything else requires a sandbox backend, and a missing backend or unsupported kernel/architecture fails closed.
- A network allowlist entry is an exact IDNA name, a `*.example.com` subdomain rule, a canonical IP literal, or `*`, optionally with `:port`. Deny rules win. Metadata, link-local, multicast, unspecified, reserved, broadcast, and host-interface addresses remain blocked even when private-network or loopback access is enabled.
- Linux masks filesystem deny rules after every grant; globs expand once at launch with fixed mask and traversal limits. macOS uses the same bounded expansion to append literal Seatbelt denies after every grant. Missing or overflowing targets fail the launch. Preexisting hard-link aliases are a documented limitation, not inode-level isolation.
- Sandboxed network traffic uses a per-invocation authenticated proxy. Tokens are random, delivered only through inherited environment variables, and never appear in launcher argv or inline Python source. Direct IP/DNS egress is blocked; DNS is resolved on the host once and the numeric address is pinned. Plain HTTP absolute-form and HTTPS `CONNECT` are supported; TLS termination is not.
- File tools and local grep apply the resolved deny policy in both workspace and host scope. A missing sandbox backend, `rg`, or socket filter blocks the operation instead of running directly.

### Search and images

`web_search`, `websearch_route` (the ordered source list), `websearch_oversample`, and provider-specific keys configure built-in web search; `websearch_searxng_url` points at a self-hosted SearXNG; `web_search_link` controls link output. Enter keys through the WebUI.

`image_compress_enabled` and `image_compress_options.max_size/quality` control image handling in the request-preparation choke point `prepare_provider_request`. The main-agent chat path, SDK `llm_generate`, and `tool_loop_agent` share that step. Provider-bound images are converted to JPEG there; the long edge is downscaled only and never upscaled. Each prepared JPEG is strictly smaller than 512 KiB (524,288 bytes) before Base64 encoding. Originals larger than 64 MiB are skipped before decoding. Animated GIF/WebP sources are dhash-sampled, at most 8 frames. Disabling compression still converts to JPEG without the configured long-edge resize, but the 512 KiB cap can still shrink the image. Cached tool-result images are prepared when appended to context with the same resize and quality settings: originals stay unchanged on disk, the 64 MiB input cap applies, each preview JPEG stays strictly below 512 KiB, and at most 2 MiB of decoded image bytes are appended per tool batch; omitted images leave a path notice in context. The main agent only materializes adapter refs to local paths and does not pre-encode chat attachments to JPEG. `max_quoted_fallback_images` and `quoted_message_parser` limit quoted and forwarded-message expansion to prevent unbounded fetching. For `quoted_message_parser`, `0` is a valid boundary: depth limits keep the root level but stop child recursion, and `max_forward_fetch=0` disables recursive `get_forward_msg` calls. Negative or invalid values fall back to defaults; this setting does not globally disable a direct quoted-message `get_msg` fallback.

## BTW model selection

When `btw.enabled` is enabled for a local Agent profile, `btw.conversation_loop.provider_id` and `btw.work_loop.provider_id` select the chat model for each loop. A configured loop model takes priority over the event/session model selection. An empty field preserves the current selection, including the profile default. Messages without an explicit work-loop marker use the conversation model. Disabling BTW ignores both overrides.

The selected provider must still be a configured chat model. An unavailable or incompatible loop provider falls back to the event/session model selection and logs a warning, so one stale setting cannot strand every request; it never silently switches to the other loop's model. Only the chat model falls back: the work loop's Computer Use runtime, read-only constraint, and tool catalog stay governed by their own fields. Existing model fallback and retry settings continue to apply to the selected primary provider.

### Computer Use boundaries

With BTW enabled, the conversation loop runs with Computer Use set to `none`, including handoffs and explicitly supplied tools. Host shell, Python, and filesystem tools stay outside its tool catalog. Ordinary Skill manuals remain available through `read_skill`.

`btw.work_loop.computer_use_runtime` accepts `inherit` (default), `none`, or `local`; a legacy `sandbox` value is treated as `none`. `inherit` uses `provider_settings.computer_use_runtime`. The effective runtime applies to the work request and its handoffs; `none` excludes computer tools even when they were explicitly declared. Disabling BTW preserves the existing Computer Use configuration. These settings select capabilities; they do not grant roles or bypass authorization, WebChat step-up, path restrictions, or local isolation checks.

## BTW loop conversation history and work hand-off

When BTW receives its first task, it creates a work conversation. Chat continues to use the session’s selected conversation. Both appear in the Dashboard. Once the platform accepts a work reply, AstrBot appends the current turn to the latest stored history. Clearing earlier turns before delivery keeps them out of the stored result.

Work inference starts with empty history by default. The conversation loop calls `submit_work_task` with a self-contained prompt. The tool returns immediately. The background task delivers its result through the response decoration and send stages. Only the conversation loop can call this tool, and both BTW and the work loop must be enabled.

Chat receives up to four recent work turns with final answers. The hand-off keeps continuation messages in their original turn, omits tool calls and results, and stays out of stored chat history. If the selected conversation is the work conversation, AstrBot reads it once. Disabling BTW limits each request to its own conversation history.

## Experimental JEV routing (R4)

[Issue #272](https://github.com/Xero-Team/AstrBot/issues/272) adds a default-off
experiment, pending comparison under [#122](https://github.com/Xero-Team/AstrBot/issues/122).
Configure a [JEV classifier](../providers/start.md#jev-system-one-classifier), then
open **More Features → BTW Dual Loop**, enable both loops and set:

```json
{
  "btw": {
    "enabled": true,
    "work_loop": { "enabled": true },
    "classifier": {
      "enabled": true,
      "provider_id": "jev_systemone",
      "fallback_provider_id": "",
      "confidence_threshold": 0.85,
      "clarify_on_uncertain": false
    }
  }
}
```

Use your actual provider ID. Disabled classification or two empty provider fields
preserve existing explicit/model-authored work submission. The experiment applies
only to admitted ordinary text on the local Agent, after the session AI switch.
Explicit `/work`, plugin-supplied requests, attachments, quoted replies, and
messages over 8,000 characters retain their existing paths.

The `choice` question offers `conversation`, `work`, `clarify`, and `unavailable`.
Input capabilities come from each loop's existing tool catalog and frozen Skill
snapshot, including Prompt, plugin/MCP/Skill assignments, runtime and surface
restrictions. There is no second capability registry. A high-confidence `work`
decision requires a work-only capability and uses existing WorkLoop submission,
request identity, delivery and execution authorization. It grants no permissions
and does not select or invoke a coding CLI itself.

A missing classifier, failure, timeout or low confidence calls the configured
chat fallback once with the same state and strict JSON output. An empty fallback
ID selects the conversation loop's model and its normal session/default fallback.
Each classification/fallback call is capped at 20 seconds, including retries;
the fallback cannot execute tools. Its self-reported confidence is not JEV's
calibrated distribution statistic: the shared threshold is experimental.

An uncertain/failed fallback stays in conversation. `clarify` does too unless
`clarify_on_uncertain` is enabled, which asks for task details directly.
`unavailable` explains that neither loop can complete the request. Every decision
that stays in conversation blocks `submit_work_task` for that request, including
indirect attempts. A new explicit `/work` remains available. Work is never
classified again; reentry, cancellation, stopping, or disabling work cannot
produce a duplicate handoff.

### Third-party data boundary

Only **current message text and resolved capability names/short summaries** are
sent to JEV and, when needed, the fallback. `state` excludes conversation history,
Prompt system text, raw tool schemas, Skill bodies, credential configuration,
local-path metadata and unrelated profile data. Text is redacted before truncation
to remove recognized credentials, tokens, URLs and absolute/relative paths. Do not
put secrets in free text: redaction cannot recognize every arbitrary secret.
The router does not log raw requests or remote error bodies; request-local results
record only decisions, model versions, usage, status and latency.

### Reproducing the experiment

`tests/fixtures/btw_routing/v1.json` freezes baseline
`9bac9db64c7e038652f8af349de5c15a4604a835`, 21 evaluation cases, paired capabilities,
labels and **proposed** thresholds. It has no tuning cases. The parent had no
versioned shared corpus at implementation time; this proposes one for R1–R4,
without claiming other candidates have been evaluated on it. Explicit `/work`
is the control. `contracts.json` separately stores scripted responses: replay
checks routing contracts, not model accuracy.

```bash
uv run python scripts/evaluate_btw_classifier.py \
  --mode contract --output .tmp/jev-routing-contract.json

# Set TYPESAFE_API_KEY before a paid live trial.
uv run python scripts/evaluate_btw_classifier.py \
  --mode live --model jev-1.13.0 --repeats 3 \
  --output .tmp/jev-routing-live.json
```

A real chat fallback additionally needs `BTW_FALLBACK_API_KEY`,
`--fallback-api-base`, and `--fallback-model` for an OpenAI-compatible service.
Optional `--input-price`/`--output-price` are JEV USD rates per million tokens;
cost excludes missing usage, failed-call billing and fallback pricing. Reports
include model versions, full prompts/questions, parameters, revisions, dirty state,
dataset hashes, per-case decisions, false/missed handoffs, latency, provider calls,
tokens and repeated-run variation. The harness never executes tools: completion,
clarification quality and duplicate side-effect outcomes need separate supervised
trials. Deterministic lifecycle tests cover execution boundaries. Replay success
does not adopt R4 or complete the parent comparison.

## BTW plugin tool assignments

When BTW is enabled in a configuration profile, **More Features → BTW Dual Loop → Plugin tool loop assignments** assigns each enabled non-system plugin's LLM tools to conversation, work, or both loops. An unassigned plugin defaults to work. Selecting both saves an explicit override; selecting work again removes it. Disabling BTW preserves normal tool availability.

The main Agent and its subagent handoffs apply the same assignment, together with existing Prompt, profile, and authorization restrictions. An assignment never grants permission to execute a tool. Plugin event handlers and explicit commands keep their existing execution path; this setting does not turn an entire plugin into a background task.

## BTW MCP tool assignments

With BTW enabled, **MCP server loop assignments** selects conversation, work, or both for every enabled MCP server. All tools from that server share the assignment in the main Agent and subagent handoffs. Servers without an override default to work; selecting both saves an explicit override, and selecting work removes it. Disabling BTW preserves ordinary MCP tool availability.

Assignments are saved per configuration profile. They control tool visibility and do not replace MCP read/write authorization or the existing connection, private-network, and redirect restrictions.

## BTW Skill visibility

With BTW enabled, **Skill loop assignments** chooses conversation, work, or both for each enabled ordinary Skill. Ordinary Skills default to both loops; choosing one loop saves an override, and choosing both removes it. Workspace Skills are available only to the work loop with the `local` runtime. Disabling BTW preserves the standard Skill selection path.

Loop assignments narrow the enabled Skills before the request's Skill snapshot is frozen. The prompt, `read_skill`, and Skill-declared tool candidates therefore use the same selection. Prompt and plugin restrictions still apply, including an empty Prompt Skill list. A loop assignment never grants execution permission: `read_skill` can read permitted Skill manuals when Computer Use is `none`, while Shell and Python remain unavailable.

## SubAgents, speech, and knowledge base

- `subagent_orchestrator.main_enable` enables handoffs.
- `remove_main_duplicate_tools` removes only tools that overlap between the main Agent and SubAgents; it defaults to `false`.
- `router_system_prompt` and `agents` define routing and SubAgents. Maintain them through the dedicated page; see [SubAgent Orchestration](../use/subagent).
- `provider_stt_settings` controls STT and its default model.
- `provider_tts_settings` controls the TTS model, dual output, file service, and a `0`–`1` trigger probability.
- `knowledge_base.names`, `knowledge_base.fusion_top_k`, and `knowledge_base.final_top_k` select default knowledge bases and retrieval counts.
- `knowledge_base.dense_weight` (`0`–`1`, default `0.9`) sets how strongly dense retrieval dominates dense/sparse fusion.
- `knowledge_base.agentic_mode` exposes knowledge-base retrieval as a model-controlled tool.

Alkaid [Long-term Memory](../use/long-term-memory) currently has no enable/disable configuration. Do not treat `provider_ltm_settings` as its switch. For recent group-message injection, see [Group Chat Context Awareness](../use/group-chat-context).

## BTW conversation entry

`btw.enabled` defaults to `false`. Enabling it sends ordinary admitted AI requests through the conversation loop and the existing Agent executor. It does not bypass message admission, session AI switches, or plugin request handling. With BTW disabled, the pipeline directly uses the current Agent request path and retains its capabilities.

When creating or updating a profile, set `btw.work_loop.max_concurrent` and `btw.work_session.max_age_seconds` to integers from `1` through `2147483647`. The classifier threshold `btw.classifier.confidence_threshold` accepts numbers from `0` through `1`, inclusive.

Automatic classifier candidates are evaluated separately. Enabling this entry does not select an automatic routing strategy.

The work executor requires `btw.work_loop.enabled`, which defaults to `false`. Tasks from the same origin execute in submission order. Queued tasks leave slots available for other origins. `btw.work_loop.max_concurrent` defaults to `2` and limits active work. The queue has no length limit. `btw.work_session.max_age_seconds` retains terminal records for `3600` seconds by default. The next session operation after expiry removes them. Active tasks stay available. When tracing is enabled, background work has its own trace, linked to the request and work session. It ends after the task finishes or is cancelled.

Detached work acknowledges receipt before execution and returns results through the current response-decoration and delivery stages, including reply content checks. Inbound stages are not rerun. WebChat keeps the original request identifier open through the final result; acknowledgement does not end the request. Temporary event files remain available to the worker and are released on completion, failure, or cancellation. Replacing or removing a profile cancels its owned work; runtime shutdown also reclaims it.

`GET /api/v1/btw/work-sessions` requires a Dashboard session. Developer API keys cannot read this route. Select a profile with `config_id`. The route applies the `btw.enabled` profile gate used by the agent path: a BTW-disabled profile returns an empty session list without reading the registry. Request `summary=true` to keep progress and counts with an empty `recent_events` list. To expand a run, query with `config_id` and `session_id`. The default response includes up to 50 recent events per delegation.

## The work loop's read-only boundary and delegation

`btw.work_loop.read_only` defaults to `true`. With it on, the work loop's tool catalog keeps only reading and searching: `astrbot_file_read_tool`, `astrbot_grep_tool`, web search, memory, and knowledge-base tools stay available, while Shell, Python, file writing and editing, and MCP tools whose `readOnlyHint` is not true are removed. `delegate_coding_task` is then the only way to write. The decision is made by meaning rather than by name: a tool that declares no `required_actions` counts as a writer, plugin tools included, because nothing vouches for it. The setting only removes capabilities: file reading still requires `btw.work_loop.computer_use_runtime` to grant `local`, and roles, path restrictions, local process isolation, WebChat step-up, and the per-capability loop assignments are unchanged. Turning `read_only` off restores the previous write capabilities.

`btw.work_loop.coding_agents` names the local CLI agents a task can be delegated to, and is configured on the Dashboard's **More Features → BTW Dual Loop** page. Each entry carries `id`, `type` (`claude_code`, `codex`, `opencode`, or `custom`), `command`, `model`, `max_output_chars`, `permission_mode` (the Claude Code permission mode, `acceptEdits` by default), `sandbox` (the Codex sandbox, `workspace-write` by default), `project_dir`, `extra_args`, `env`, `timeout_seconds`, and `providers`. `permission_mode` and `sandbox` are policies the CLI itself enforces, not operating-system isolation: the defaults keep an agent writing inside its task folder, a configured `project_dir` is added to what it may write, and `bypassPermissions` and `danger-full-access` must be configured explicitly. Claude Code runs non-interactively under `-p`, so there is no terminal to answer a permission prompt, and `acceptEdits` approves edits alone: a task that runs shell commands -- a test suite, a git command -- waits until `timeout_seconds` expires, and such a task has to choose `bypassPermissions` deliberately. OpenCode has neither a permission mode nor a sandbox setting: AstrBot's inline layer denies `doom_loop`, because a headless run cannot answer that prompt, and grants a configured `project_dir` through `external_directory`. Every other rule comes from the operator's own OpenCode configuration. In non-interactive `opencode run`, requests that would otherwise ask are rejected automatically unless the operator opts into `--auto` through `extra_args`; `--auto` approves every request that is not explicitly denied. A delegation starts a local process that writes to the filesystem, so `delegate_coding_task` is authorized as `tool.local_exec` and `tool.file_write`: this work loop's Computer Use runtime must be `local`. `inherit` resolves to `none` before the request is built, so only an explicit `local` runtime selects delegation. The `none` default of `provider_settings.computer_use_runtime` turns off file reading and delegation together, and surface elevation such as WebChat step-up and the per-capability loop assignments still apply.

`delegate_coding_task` writes each task to `<btw.work_loop.workspace_root>/<session id>-<agent id>-<run id>/TASK.md`. An empty `workspace_root` selects `btw/workspaces` inside the data directory. Each run has its own folder. The agent output goes to `output.log`, and each parsed event is appended to `events.jsonl`. The `run.json` summary includes the effective timeout and its source. It refreshes every 32 events or on the next event after one second, and records the final state on exit. Trace records `coding_agent_start`, `coding_agent_event` and `coding_agent_end`. Use `/work status` to see the agent, latest action, event count and tool-call count.

Claude Code, Codex and OpenCode use separate stream adapters. Each adapter forwards normalized events and retains the latest answer. The OpenCode adapter accepts both `callID` and `id` tool fields. The final result includes the execution status, exit code, artifact paths and the agent’s final answer.

Execution uses the shorter of the agent’s `timeout_seconds` (default `1800` seconds) and `agent_runner.config.misc.tool_call_timeout` (default `120` seconds). To allow a ten-minute task, set both to at least `600`. Process cleanup and log finalization can take additional time. The deadline also applies when a helper keeps the output pipe open after its parent exits.

Artifacts use `<task folder>/file` and `project/file` to distinguish the task folder from an external `project_dir`, even for identical filenames. Git work trees use status changes and commits made during the run. If the project contains the workspace root, the project listing skips the current task folder and recognized sibling runs. Plain directories use file modification times and a limit of 20,000 entries per root. The report lists up to 50 artifacts in total and indicates when scanning or listing was truncated.

For Claude Code, Codex and OpenCode, a profile can specify `providers` and `active_provider`. If the selection is missing or invalid, AstrBot uses the first available preset. If the active preset has a `base_url` or `api_key`, AstrBot adds a provider layer for the delegation. Claude Code uses `--settings` with a file in the data directory. Codex uses `--profile` with `$CODEX_HOME/astrbot-btw-<agent slug>-<preset suffix>.config.toml`. OpenCode reads inline configuration from `OPENCODE_CONFIG_CONTENT`. A relative `CODEX_HOME` in the agent’s environment resolves from the task folder. Generated filenames distinguish non-ASCII, case-folded and truncated IDs. A suffix derived from the effective non-secret settings separates different presets even when profiles share an agent ID. Repeating a run or rotating a key reuses the same layer. Preset keys pass through the child environment and stay out of the generated layer. If the agent model is empty, the active preset’s model takes precedence over the CLI default. Custom commands use the entry’s `env` settings.

Manual switches use the separate `btw.cli_providers` list described below.

With `btw.work_loop.report_via_conversation` enabled (the default), the final answer ends with a single execution status and artifact list. Streams append the report after the body finishes. Tool preambles do not announce completion. Disabling this option delivers the work result directly. If the platform accepts only part of a reply or cannot confirm delivery, an otherwise successful task is marked `unconfirmed`. A failed send changes it to `failed`.

## Switching a coding CLI's own global configuration

`btw.cli_providers` is the provider list edited at **More Features → CLI Global Config** (`/cli-config`). It is ordinary configuration: the entries are saved with the profile, and so is `api_key`, like any other provider credential. Each entry carries `id`, `name`, an optional `cli` (`claude_code` or `codex`; empty means either CLI may use it, while an entry added in the Dashboard always names the section it came from), `base_url`, `model`, `note`, and `api_key`. The `id` is unique across the whole list.

After you click **Switch** and confirm, the page saves all pending provider changes on this page to the running profile, then switches the CLI using the selected entry's `id`. A failed save or cancelled verification stops the switch. If saving requires a TOTP code, complete verification and save successfully, then click **Switch** again. Writing the CLI file still requires its own step-up verification.

AstrBot adds no provider layer when no preset is available or the effective preset has neither an endpoint nor a key. The CLI then uses its own rules for environment variables, login and host configuration. Changing global settings can therefore affect these delegations. Even with a provider layer, the CLI decides how to resolve unspecified options.

Before the first switch, AstrBot backs up an existing configuration file as `.astrbot-backup`. **Take back** restores that original, replacing any manual edits made since the first switch. Save a copy first if you need those edits. If the file did not exist, a `.astrbot-created` marker records its absence. Later switches keep that marker so **Take back** can remove managed entries and preserve unrelated settings added since. Writes use a temporary file and atomic replacement. Credential files use mode `0o600`. Responses report only whether a key is present.

Claude Code uses the `env` block in `~/.claude/settings.json` for `ANTHROPIC_BASE_URL`, `ANTHROPIC_MODEL` and `ANTHROPIC_AUTH_TOKEN`. Codex uses a marked section in `~/.codex/config.toml` and stores keys in `~/.codex/auth.json`. Before switching, AstrBot checks the JSON objects and validates the original and proposed TOML. Invalid files, duplicate definitions or an unclosed section stop the switch. Reading status requires `platform.read`. Switching and taking back require `coding_cli.config.write` and step-up verification.

## WebUI and authentication

Important `dashboard` defaults:

| Key                      | Default          | Meaning                                                                                                                          |
| ------------------------ | ---------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `enable`                 | `true`           | Enable the WebUI/API.                                                                                                            |
| `username`               | `astrbot`        | Initial username.                                                                                                                |
| `host`                   | `127.0.0.1`      | Listen on loopback only. Remote access requires an explicit `0.0.0.0` or interface binding plus firewall/reverse-proxy controls. |
| `port`                   | `6185`           | HTTP(S) listening port.                                                                                                          |
| `max_content_length_mb`  | `512`            | Default Dashboard API request body limit in MB; over-limit requests return 413 in MB. Restart to apply.                          |
| `trust_proxy_headers`    | `false`          | Trust `X-Forwarded-For` / `X-Real-IP` only behind a controlled reverse proxy.                                                    |
| `auth_rate_limit.enable` | `true`           | Rate-limit login, TOTP, and other authentication endpoints.                                                                      |
| `totp.*`                 | Managed by WebUI | Dashboard TOTP snapshot retained for configuration export; it is not the authority for account authentication.                   |
| `ssl.enable`             | `false`          | Terminate TLS in AstrBot using the certificate, key, and optional CA path fields.                                                |

When `ssl.enable` is set, startup fails if the certificate, key, or configured CA file is missing. The Dashboard never falls back to cleartext HTTP; fix the paths or disable TLS explicitly.

Passwords are stored as PBKDF2 hashes in `pbkdf2_password`. New writes clear the legacy `password` field. MD5 values written by older releases are no longer accepted for login: startup rotates them to a newly generated random password stored in `pbkdf2_password` and requires a change after login. Never write plaintext into either field or manually exchange hashes. To recover access, run:

```bash
uv run astrbot run --reset-password
```

The source entry point also accepts `uv run main.py --reset-password`. The new temporary password is shown only on an attached operator terminal and must be changed after login. For non-interactive startup, provide `ASTRBOT_DASHBOARD_INITIAL_PASSWORD` for that run.

Dashboard accounts have stable `account_id` values. Their TOTP secret, recovery-code hash, and trusted devices are stored per account. The Security page synchronizes the `dashboard.totp` snapshot for configuration export and UI use, but login and high-risk operations validate only the account record. Do not edit that snapshot manually, copy TOTP fields between accounts, or treat it as a recovery-code bypass.

## System, logging, and response decoration

- `t2i.enable` and `t2i.word_threshold` render long **output results** as images. `t2i.active_template` is maintained by the template manager.
- `t2i.use_file_service` publishes rendered output through a file-token URL and requires a correct `callback_api_base`.
- `http_proxy` / `no_proxy` are the global outbound proxy and bypass list. They are no longer exported as process `HTTP_PROXY`. When AstrBot runs in Docker, use an address reachable from the container; see [Deploy with Docker](/en/deploy/astrbot/docker#configure-an-http-proxy-in-docker).
- Telegram applies this explicit route to both Bot API requests and `getUpdates` long polling. When no proxy applies, both clients connect directly without inheriting process proxy variables.
- Providers and platforms use three-state `proxy_mode`: `inherit` follows the global config, `direct` disables environment proxies, and `custom` uses only that item's `proxy_url`. An empty string no longer means both inherit and direct.
- No GitHub mirrors are provided by default. Plugin `download_url` values and prefix mirrors must be public HTTPS origins; private and non-HTTPS targets are rejected.
- `platform_settings.segmented_reply` remains a UX feature and stays off by default. Telegram, Discord, and WeCom hard-limit splitting is handled by the send path.
- `log.level` and `log.file_*` control the console Loguru sink, the root logger, plugin loggers without an override, and rotating file logs. `log.level` applies to terminal output, not only the file sink. File logs use the same redacting sink: recognized secret fields, Bearer tokens, URLs, and absolute paths are replaced before write. Cookies, private chat, and custom secrets are not guaranteed; review logs before sharing.
- `trace.enable` is the Trace collection switch; `trace.db_path`, `trace.db_max_mb`, and `trace.retention_days` control its bounded SQLite history.
- `temp_dir_max_size` limits `data/temp` in MiB and defaults to `1024`; a background task removes older files when the limit is exceeded.
- `timezone` is an IANA timezone and defaults to `Asia/Shanghai`.
- `callback_api_base` is the externally reachable base used to build callback and file URLs. It does not change the listening address.
- `plugin_set` limits plugins for the profile; `["*"]` means all and an empty list means none.

## Process-level environment overrides

Only a small set of startup values have environment overrides. There is no general configuration-key-to-environment-variable mapping.

| Environment variable                                                                                     | Purpose                                                                                                          |
| -------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| `ASTRBOT_ROOT`                                                                                           | Relocate the runtime root.                                                                                       |
| `DASHBOARD_HOST` / `ASTRBOT_DASHBOARD_HOST`                                                              | Override the WebUI bind address.                                                                                 |
| `DASHBOARD_PORT` / `ASTRBOT_DASHBOARD_PORT`                                                              | Override the WebUI port.                                                                                         |
| `DASHBOARD_SSL_ENABLE` / `ASTRBOT_DASHBOARD_SSL_ENABLE`                                                  | Override direct WebUI TLS.                                                                                       |
| `DASHBOARD_SSL_CERT`, `DASHBOARD_SSL_KEY`, `DASHBOARD_SSL_CA_CERTS`, and their `ASTRBOT_`-prefixed forms | Override TLS files.                                                                                              |
| `ASTRBOT_DASHBOARD_INITIAL_PASSWORD`                                                                     | Supply the initial password during first initialization or an explicit reset; password validation still applies. |

Publishing container port `6185` does not override loopback binding. Set the host as well; see [Docker Deployment](../deploy/astrbot/docker).

## Configuration change checklist

1. Confirm that the key exists in the current `DEFAULT_CONFIG` and WebUI metadata.
2. Change it in the WebUI, or stop AstrBot before editing strict JSON.
3. Never expose credentials, TOTP secrets, JWT secrets, or access tokens in issues, logs, or diffs.
4. After restart, inspect logs for removed fields, Provider load failures, or adapter reload failures.
5. Retest network boundaries after changing binding, proxy headers, TLS, Computer Use, MCP, or callback URLs.
6. Validate the default Provider, Prompt, plugin pool, and message-session bindings for every profile; the default profile does not automatically represent all profiles.
