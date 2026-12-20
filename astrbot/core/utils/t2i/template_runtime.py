import logging
import re
from functools import lru_cache
from pathlib import Path

from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml
from mdit_py_plugins.dollarmath import dollarmath_plugin

try:
    from latex2mathml.converter import convert as latex_to_mathml
except ImportError:  # pragma: no cover - fallback depends on runtime setup
    latex_to_mathml = None

try:
    from pykatex import OUTPUT_MATHML
    from pykatex import renderToString as katex_render_to_string
except ImportError:  # pragma: no cover - fallback depends on runtime setup
    OUTPUT_MATHML = None
    katex_render_to_string = None

SHIKI_RUNTIME_SCRIPT_ID = "astrbot-t2i-shiki-runtime"
SHIKI_RUNTIME_TEMPLATE_PATTERN = re.compile(
    r"\{\{-?\s*shiki_runtime\s*\|\s*safe\s*-?\}\}"
)
JINJA_RAW_OPEN_PATTERN = re.compile(r"{%-?\s*raw\s*-?%}")
JINJA_RAW_CLOSE_PATTERN = re.compile(r"{%-?\s*endraw\s*-?%}")
CODE_BLOCK_PATTERN = re.compile(r"```|~~~|<pre\b|<code\b", re.IGNORECASE)
INDENTED_CODE_PATTERN = re.compile(r"(?:^|\r?\n[ \t]*\r?\n)(?:>[ \t]*)*(?: {4,}|\t)\S")
_BOLD_LABEL_PATTERN = re.compile(
    r"(?<!\*)(\*\*(?![\s*])(?:(?!\*\*).)*?)(?!\*)([^\w\s])\*\*(?=\w)"
)

logger = logging.getLogger("astrbot")


@lru_cache(maxsize=1)
def get_markdown_renderer() -> MarkdownIt:
    markdown_it = (
        MarkdownIt(
            "commonmark",
            {
                "html": False,
                "breaks": False,
            },
        )
        .enable("table")
        .enable("strikethrough")
        .use(dollarmath_plugin)
    )

    def render_math_inline(self, tokens, idx, options, env) -> str:
        _ = self, options, env
        return _render_math(tokens[idx].content, display_mode=False)

    def render_math_block(self, tokens, idx, options, env) -> str:
        _ = self, options, env
        return _render_math(tokens[idx].content, display_mode=True)

    markdown_it.add_render_rule("math_inline", render_math_inline)
    markdown_it.add_render_rule("math_block", render_math_block)
    return markdown_it


def _mask_bold_label_punctuation(text: str) -> tuple[str, list[str], str]:
    if "**" not in text:
        return text, [], ""
    placeholder = next(
        (chr(code) for code in range(0xE000, 0xF900) if chr(code) not in text),
        "",
    )
    if not placeholder:
        return text, [], ""
    label_symbols: list[str] = []

    def mask(match: re.Match[str]) -> str:
        label_symbols.append(match.group(2))
        return f"{match.group(1)}{placeholder}**"

    masked = _BOLD_LABEL_PATTERN.sub(mask, text)
    return masked, label_symbols, placeholder


def render_markdown(text: str) -> str:
    masked, label_symbols, placeholder = _mask_bold_label_punctuation(text)
    rendered = get_markdown_renderer().render(masked)
    for symbol in label_symbols:
        rendered = rendered.replace(placeholder, escapeHtml(symbol), 1)
    return rendered


def _render_math(expression: str, *, display_mode: bool) -> str:
    expression = expression.strip()
    if not expression:
        return ""

    if katex_render_to_string is not None and OUTPUT_MATHML is not None:
        try:
            return katex_render_to_string(
                expression,
                displayMode=display_mode,
                output=OUTPUT_MATHML,
                throwOnError=False,
            )
        except Exception as exc:
            logger.debug("Failed to render math with pykatex: %s", exc)

    if latex_to_mathml is not None:
        try:
            mathml = latex_to_mathml(
                expression,
                display="block" if display_mode else "inline",
            )
            return f'<span class="katex katex--fallback">{mathml}</span>'
        except Exception as exc:
            logger.debug("Failed to render math with latex2mathml: %s", exc)

    escaped_expression = (
        expression.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )
    if display_mode:
        return f'<pre class="math-fallback">{escaped_expression}</pre>'
    return f"<code>{escaped_expression}</code>"


@lru_cache(maxsize=1)
def get_shiki_runtime() -> str:
    runtime_path = (
        Path(__file__).resolve().parent / "template" / "shiki_runtime.iife.js"
    )
    if not runtime_path.exists():
        logger.error(
            "T2I Shiki runtime not found at %s. Run `cd dashboard && pnpm run build:t2i-shiki-runtime` to regenerate it. Continuing without code highlighting.",
            runtime_path,
        )
        return ""

    try:
        runtime = runtime_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        logger.warning(
            "Failed to load T2I Shiki runtime from %s: %s. Continuing without code highlighting.",
            runtime_path,
            err,
        )
        return ""

    return re.sub(r"</(script)", r"<\/\1", runtime, flags=re.IGNORECASE)


def _has_code_marker(root: object) -> bool:
    stack = [root]
    seen: set[int] = set()
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if CODE_BLOCK_PATTERN.search(item) or INDENTED_CODE_PATTERN.search(item):
                return True
            continue
        item_id = id(item)
        if item_id in seen:
            continue
        if isinstance(item, dict):
            seen.add(item_id)
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            seen.add(item_id)
            stack.extend(item)
    return False


def prepare_shiki_runtime(tmpl_str: str, tmpl_data: dict) -> tuple[str, dict]:
    """Inject the Shiki runtime placeholder only for code-capable templates."""
    if SHIKI_RUNTIME_TEMPLATE_PATTERN.search(tmpl_str):
        return tmpl_str, tmpl_data | {"shiki_runtime": get_shiki_runtime()}

    if SHIKI_RUNTIME_SCRIPT_ID in tmpl_str or "AstrBotT2IShiki" not in tmpl_str:
        return tmpl_str, tmpl_data

    if not (
        "renderCodeToHtml" in tmpl_str
        or "normalizeLanguage" in tmpl_str
        or _has_code_marker(tmpl_data)
        or CODE_BLOCK_PATTERN.search(tmpl_str)
    ):
        return tmpl_str, tmpl_data

    runtime = get_shiki_runtime()
    if not runtime:
        return tmpl_str, tmpl_data

    script = (
        f'<script id="{SHIKI_RUNTIME_SCRIPT_ID}">'
        "{{ shiki_runtime | safe }}</script>"
    )
    head = re.search(r"</head\s*>", tmpl_str, re.IGNORECASE)
    index = head.start() if head else 0
    last_open = max(
        (m.start() for m in JINJA_RAW_OPEN_PATTERN.finditer(tmpl_str, 0, index)),
        default=-1,
    )
    last_close = max(
        (m.start() for m in JINJA_RAW_CLOSE_PATTERN.finditer(tmpl_str, 0, index)),
        default=-1,
    )
    if last_open > last_close:
        script = f"{{% endraw %}}{script}{{% raw %}}"
    tmpl_str = tmpl_str[:index] + script + tmpl_str[index:]
    return tmpl_str, tmpl_data | {"shiki_runtime": runtime}
