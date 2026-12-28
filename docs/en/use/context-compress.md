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
