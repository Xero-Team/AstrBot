import logging
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

from markdown_it import MarkdownIt
from markdown_it.rules_core import StateCore
from markdown_it.token import Token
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
    markdown_it.core.ruler.before(
        "text_join",
        "bold_label_punctuation",
        _rewrite_bold_label_text,
    )
    return markdown_it


def _is_punctuation_or_symbol(char: str) -> bool:
    return unicodedata.category(char)[0] in {"P", "S"}


def _find_bold_label_matches(text: str) -> list[tuple[int, int, str, int]]:
    matches: list[tuple[int, int, str, int]] = []
    index = 0
    length = len(text)
    while index + 2 < length:
        if text[index : index + 2] == "**" and (index == 0 or text[index - 1] != "*"):
            label_start = index + 2
            first = text[label_start]
            if not first.isspace() and first != "*":
                closing = text.find("**", label_start + 1)
                if closing > label_start:
                    symbol = text[closing - 1]
                    following = closing + 2
                    if (
                        symbol != "*"
                        and _is_punctuation_or_symbol(symbol)
                        and following < length
                        and not text[following].isspace()
                        and not _is_punctuation_or_symbol(text[following])
                    ):
                        matches.append(
                            (index, following, text[label_start:closing], closing)
                        )
                        index = following
                        continue
        index += 1
    return matches


def _rewrite_text_run(tokens: list[Token]) -> list[Token]:
    """Rewrite bold labels within one run of plain and escaped text tokens."""
    combined_parts: list[str] = []
    plain: list[bool] = []
    for token in tokens:
        combined_parts.append(token.content)
        plain.extend([token.type == "text"] * len(token.content))
    combined = "".join(combined_parts)
    matches = [
        match
        for match in _find_bold_label_matches(combined)
        if plain[match[0]]
        and plain[match[0] + 1]
        and plain[match[3]]
        and plain[match[3] + 1]
    ]
    if not matches:
        return tokens

    level = tokens[0].level
    rewritten: list[Token] = []
    cursor = 0
    for start, end, label, _ in matches:
        if start > cursor:
            rewritten.append(
                Token(
                    "text",
                    "",
                    0,
                    level=level,
                    content=combined[cursor:start],
                )
            )
        rewritten.append(Token("strong_open", "strong", 1, level=level, markup="**"))
        rewritten.append(Token("text", "", 0, level=level + 1, content=label))
        rewritten.append(Token("strong_close", "strong", -1, level=level, markup="**"))
        cursor = end
    if cursor < len(combined):
        rewritten.append(
            Token(
                "text",
                "",
                0,
                level=level,
                content=combined[cursor:],
            )
        )
    return rewritten


def _rewrite_bold_label_text(state: StateCore) -> None:
    def rewrite(tokens: list[Token]) -> list[Token]:
        rewritten: list[Token] = []
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token.type not in {"text", "text_special"}:
                if token.children:
                    token.children = rewrite(token.children)
                rewritten.append(token)
                index += 1
                continue
            run_end = index + 1
            while run_end < len(tokens) and tokens[run_end].type in {
                "text",
                "text_special",
            }:
                run_end += 1
            rewritten.extend(_rewrite_text_run(tokens[index:run_end]))
            index = run_end
        return rewritten

    state.tokens = rewrite(state.tokens)


def render_markdown(text: str) -> str:
    return get_markdown_renderer().render(text)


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


def _has_indented_code_block(text: str) -> bool:
    if "    " not in text and "\t" not in text:
        return False
    return any(
        token.type == "code_block" for token in get_markdown_renderer().parse(text)
    )


def _has_code_marker(root: object) -> bool:
    stack = [root]
    seen: set[int] = set()
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if CODE_BLOCK_PATTERN.search(item) or _has_indented_code_block(item):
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
