# Context Compression

When the local Agent Runner approaches a model's context-window limit, AstrBot automatically summarizes older messages so the request does not fail because of an oversized context. Recent conversation turns are preserved exactly.

![Context compression settings](https://files.astrbot.app/docs/source/images/context-compress/image.png)

## Configure compression

1. Open **Config** in the WebUI sidebar and select the profile your bot uses.
2. Go to **AI → Advanced → Context Management Strategy**. If this section is missing, confirm that you are using AstrBot Built-in AI and that **Enable AI** is on. See [Agent Execution Mode](./agent-runner.md) for switching modes.
3. Choose a **Compression Model** or leave it empty to use the current chat model.
4. Expand **More Settings** to adjust **Context Compression Instruction**, **Recent Context Token Ratio to Keep**, or **Fallback context window size**.
5. Click **Save Configuration** at the bottom right.

After an upgrade, AstrBot ignores previous turn limits and truncation settings; profiles that used to discard old turns now summarize them with a model. Each summary requires an extra model request and may incur a charge.

## When compression runs

AstrBot checks the context before every Agent step. This includes the next model call after a tool finishes. Compression is triggered when the estimated context usage exceeds **82%** of the model's context window.

Within one run, only the first step uses the **82%** soft threshold. Later steps keep the existing prefix even above 82% and compress only when the estimated usage exceeds the **100%** hard context window, so a tool loop does not rewrite history mid-run and invalidate the provider's prompt-prefix cache.

When using Gemini's reported usage to decide whether to compress, AstrBot excludes separately reported internal thinking tokens. They still count toward model usage.

The window size is resolved in this order:

1. Use `max_context_tokens` from the model configuration.
2. If it is unset or not positive, look up the model in AstrBot's built-in model metadata.
3. If the model is still unknown, use `agent_runner.config.compression.fallback_max_tokens`, which defaults to `128000`.

For custom model IDs or model names rewritten by a proxy, set an accurate `max_context_tokens` value on the model. A value that is too large can let the provider reject the request first; a value that is too small causes premature compression.

![Model context-window setting](https://files.astrbot.app/docs/source/images/context-compress/image1.png)

## How compression works

AstrBot asks the compression model to summarize complete older turns, then combines that summary with the most recent original turns.

- `agent_runner.config.compression.provider_id` selects the chat model used for summarization. When left empty, AstrBot uses the model active for the current session.
- `agent_runner.config.compression.keep_recent_ratio` is the share of the pre-compression token count preserved as exact recent context. It defaults to `0.15`, is clamped to the range `0`–`0.3`, and is mapped to whole conversation turns rather than splitting a turn. AstrBot also tries to preserve the active, latest user request exactly.
- `agent_runner.config.compression.instruction` overrides the summary instruction.

The default instruction asks the summary to preserve:

1. every core topic, its outcome, and the latest primary focus;
2. tool-call counts and the most valuable tool results;
3. files, documents, code, references, and paths that may be needed later;
4. the user's original goal and current progress;
5. the user's language, plus the latest result and concrete next step for work in progress.

Messages the model has not seen yet, such as input added after the latest tool batch, stay in the exact recent context instead of being folded into the summary.

If the configured compression model is unavailable, AstrBot reports that error when preparing the chat request; select another model or clear **Compression Model**. If the summary model fails or returns an empty summary, AstrBot stops the request, reports the error, and keeps the original conversation history instead of truncating it.

If the summary and recent messages are still over the model's window, AstrBot keeps them together. The chat model may then report a context limit error; reduce the input or tool-output size, or choose a model with a larger context window.

## Old-turn tool-chain compression

Long conversations below the summary threshold can still drop cheap tokens from older turns. The feature is off by default and is configured under `provider_settings.tool_history_policy`:

- `compress_old_turns` enables old-turn compression and defaults to `false`.
- `keep_recent_turns` keeps the newest rounds with their full tool chains and reasoning, defaults to `3`, and is clamped to at least `1`, so the active tool loop is never dismantled.
- `compress_batch_size` sets the staircase step size and defaults to `5`. The boundary advances only after a whole batch of compressible older rounds accumulates, keeping the compressed prefix stable within a batch for prompt-cache reuse.

When enabled, rounds older than the keep window:

1. collapse a complete `assistant(tool_calls) + tool` chain into a single visible assistant text message, using placeholder text when no visible text exists;
2. drop reasoning content (`ThinkPart`) from historical assistant/tool messages;
3. preserve `_turn_continuation` round semantics and checkpoint bindings;
4. skip messages carrying `provider_state` and incomplete tool chains so tool-call pairing stays valid.

Recent rounds and every message inside the active tool loop stay untouched, so Anthropic thinking and signature blocks are not removed there. The projection runs before token-based summarization, so the estimated context token count drops once old turns are compressed.

## Manual and nightly idle compaction

Beyond automatic pre-request compression, you can compact a conversation on demand or let AstrBot compact idle conversations at night:

- `/conversation compact` immediately summarizes the current conversation with the same compression model and `keep_recent_ratio` setting, saving the pre-compression history as a snapshot. It supports the local Agent Runner only; a failed summary, a missing model, or a history update during compaction skips the write-back and keeps the original history.
- `/conversation snapshot [--index N|-i N] [--page N|-p N]` shows retained pre-compression snapshots, defaulting to the newest one with six entries per page. Each conversation keeps the five newest snapshots, and deleting the conversation or its user removes them.

Nightly idle compaction is off by default and lives under `agent_runner.config.upkeep.night_compact`:

- `enable` turns the job on and defaults to `false`.
- `hour` is the local hour from `0` to `23` and defaults to `3`.
- `threshold_ratio` is the share of the model context window the estimated history must exceed before compaction runs. It defaults to `0.8` and is clamped to `0`–`1`.

AstrBot checks hourly and only compacts conversations updated within the last seven days, idle for at least 30 minutes, and whose profile enables nightly compaction at the current hour. Manual and nightly compaction share a cap of two concurrent summary tasks. One failed conversation does not stop the scan, and its history stays unchanged. Nightly snapshots use the `night` source label.

## Prompt caching

To let providers reuse prompt prefixes, AstrBot keeps the rest of the request structure stable:

- Tool schemas are sorted by tool name for every protocol, so plugin load order cannot change the tool-prefix section.
- Anthropic requests set `cache_control` breakpoints on the last system block and the last cacheable history block only after history sanitization.
- OpenAI Chat Completions sources send a stable `prompt_cache_key` when `enable_prompt_cache_key` is on (derived from the conversation first, then the system-prompt prefix). It is enabled by default for the official OpenAI source and off by default for other OpenAI-compatible sources. If the endpoint rejects the field with HTTP 400/422, AstrBot retries without it and remembers that model.
- Setting `prompt_cache_key` explicitly in the source's custom request-body parameters overrides the generated key; setting it to `null` opts out of the automatic key.
