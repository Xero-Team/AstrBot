"""Deferred tool discovery for requests with large tool catalogs.

One request's assembled, authorized ToolSet is partitioned into core tools
that are always shown to the model and deferred tools reachable through the
generic ``tool_search`` tool. Discovery only ranks tools from that request
catalog; it never widens the catalog, and execution authorization stays at
the shared execution boundary.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from astrbot.core.agent.tool import FunctionTool, ToolSet

TOOL_SEARCH_TOOL_NAME = "tool_search"
TOOL_SEARCH_ACTION = "tool.search"
DEFAULT_TOOL_SEARCH_THRESHOLD = 25
DEFAULT_TOOL_SEARCH_MAX_RESULTS = 5
_BM25_K1 = 1.5
_BM25_B = 0.75

_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_WORD_RE = re.compile(r"[^\W_]+")


def tokenize_search_text(text: str) -> list[str]:
    """Split search text into lowercase word and CJK n-gram tokens.

    Args:
        text: Tool metadata or a discovery query.

    Returns:
        Word tokens for non-CJK text plus single characters and bigrams for
        every CJK run, so Chinese queries match without third-party tokenizers.
    """
    lowered = (text or "").lower()
    latin_text = _CJK_CHAR_RE.sub(" ", lowered)
    tokens = _WORD_RE.findall(latin_text)
    for run in _CJK_RUN_RE.findall(lowered):
        tokens.extend(run)
        tokens.extend(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _search_document(tool: FunctionTool) -> str:
    return f"{getattr(tool, 'name', '')} {getattr(tool, 'description', '')}"


class ToolSearchIndex:
    """Rank deferred tools with a small pure-stdlib BM25 index.

    The index is immutable after construction. :meth:`search` returns only
    tools with a positive score, ranked by descending relevance.
    """

    def __init__(self, tools: tuple[FunctionTool, ...] = ()) -> None:
        self.tools = tuple(tools)
        self._term_freqs: list[Counter[str]] = []
        self._lengths: list[int] = []
        self._document_freqs: Counter[str] = Counter()
        for tool in self.tools:
            tokens = tokenize_search_text(_search_document(tool))
            counts = Counter(tokens)
            self._term_freqs.append(counts)
            self._lengths.append(len(tokens))
            self._document_freqs.update(counts.keys())
        self._average_length = (
            sum(self._lengths) / len(self._lengths) if self._lengths else 0.0
        )

    def search(
        self, query: str, *, max_results: int = DEFAULT_TOOL_SEARCH_MAX_RESULTS
    ) -> list[tuple[FunctionTool, float]]:
        """Return matching tools ordered by BM25 score.

        Args:
            query: Natural-language capability description.
            max_results: Maximum number of matches to return.

        Returns:
            ``(tool, score)`` pairs with ``score > 0``, highest score first.
        """
        if max_results <= 0 or not self.tools or self._average_length <= 0:
            return []
        query_tokens = tokenize_search_text(query)
        if not query_tokens:
            return []
        document_count = len(self.tools)
        scored: list[tuple[FunctionTool, float]] = []
        for index, tool in enumerate(self.tools):
            term_freqs = self._term_freqs[index]
            length = self._lengths[index]
            score = 0.0
            for token in query_tokens:
                term_frequency = term_freqs.get(token, 0)
                if term_frequency == 0:
                    continue
                document_frequency = self._document_freqs.get(token, 0)
                inverse_document_frequency = math.log(
                    1.0
                    + (document_count - document_frequency + 0.5)
                    / (document_frequency + 0.5)
                )
                denominator = term_frequency + _BM25_K1 * (
                    1.0 - _BM25_B + _BM25_B * length / self._average_length
                )
                score += (
                    inverse_document_frequency
                    * term_frequency
                    * (_BM25_K1 + 1.0)
                    / denominator
                )
            if score > 0:
                scored.append((tool, score))
        scored.sort(key=lambda item: (-item[1], item[0].name))
        return scored[:max_results]


class DiscoveryState:
    """Append-only record of tools discovered during one run.

    The state lives on the runner rather than in message history, so context
    compaction cannot drop tools the model already discovered.
    """

    def __init__(self) -> None:
        self._names: list[str] = []
        self._seen: set[str] = set()

    def add(self, tool_name: str) -> bool:
        """Record a tool name if it is new.

        Args:
            tool_name: Name of a tool in the request catalog.

        Returns:
            True when the name was newly recorded.
        """
        if tool_name in self._seen:
            return False
        self._seen.add(tool_name)
        self._names.append(tool_name)
        return True

    def names(self) -> tuple[str, ...]:
        """Return discovered tool names in discovery order."""
        return tuple(self._names)

    def __contains__(self, tool_name: str) -> bool:
        return tool_name in self._seen

    def __len__(self) -> int:
        return len(self._names)


def _is_core_tool(tool: FunctionTool, *, auto_load_builtin: bool) -> bool:
    from astrbot.core.agent.handoff import HandoffTool
    from astrbot.core.agent.mcp_client import MCPTool
    from astrbot.core.tool_catalog import TOOL_TASK_TOOL_NAME

    if isinstance(tool, HandoffTool):
        return True
    if tool.name == TOOL_TASK_TOOL_NAME:
        # Timeout reminders name this tool directly, so it must stay in the
        # provider schema even when builtins are deferred.
        return True
    if isinstance(tool, MCPTool):
        return False
    # Builtins carry no plugin module path; MCP tools were handled above.
    return auto_load_builtin and not getattr(tool, "handler_module_path", None)


@dataclass(slots=True)
class ToolSearchCatalog:
    """One request's partition into core and deferred tools."""

    core_tools: tuple[FunctionTool, ...]
    deferred_tools: tuple[FunctionTool, ...]
    _by_name: dict[str, FunctionTool] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._by_name = {
            tool.name: tool for tool in (*self.core_tools, *self.deferred_tools)
        }

    @classmethod
    def from_tool_set(
        cls, tool_set: ToolSet, *, auto_load_builtin: bool
    ) -> ToolSearchCatalog:
        """Partition active tools, sorted by name for stable ordering."""
        core: list[FunctionTool] = []
        deferred: list[FunctionTool] = []
        for tool in sorted(tool_set.tools, key=lambda item: item.name):
            if not getattr(tool, "active", True):
                continue
            if _is_core_tool(tool, auto_load_builtin=auto_load_builtin):
                core.append(tool)
            else:
                deferred.append(tool)
        return cls(core_tools=tuple(core), deferred_tools=tuple(deferred))

    def get_tool(self, name: str) -> FunctionTool | None:
        """Look up a tool by name across both partitions."""
        return self._by_name.get(name)


def partition_tool_set(
    tool_set: ToolSet | None,
    *,
    threshold: int = DEFAULT_TOOL_SEARCH_THRESHOLD,
    auto_load_builtin: bool = True,
) -> ToolSearchCatalog | None:
    """Partition a request tool set when it exceeds the discovery threshold.

    Args:
        tool_set: The request's assembled, authorized tool set.
        threshold: Maximum active tool count kept fully inlined. A non-positive
            value disables discovery.
        auto_load_builtin: Whether builtin tools stay in the core partition.

    Returns:
        A catalog with at least one deferred tool, or None when discovery is
        unnecessary, disabled, or collides with an existing ``tool_search``.
    """
    if tool_set is None or threshold <= 0:
        return None
    if any(
        getattr(tool, "name", None) == TOOL_SEARCH_TOOL_NAME for tool in tool_set.tools
    ):
        return None
    active_count = sum(1 for tool in tool_set.tools if getattr(tool, "active", True))
    if active_count <= threshold:
        return None
    catalog = ToolSearchCatalog.from_tool_set(
        tool_set, auto_load_builtin=auto_load_builtin
    )
    if not catalog.deferred_tools:
        return None
    return catalog


def assemble_discovery_tool_set(
    catalog: ToolSearchCatalog,
    discovery_state: DiscoveryState | None,
    tool_search_tool: FunctionTool | None,
) -> ToolSet:
    """Build the provider-facing tool set: core, discovery, then discovered.

    The core prefix stays identical across turns; discovered tools only ever
    append in discovery order.
    """
    tools: list[FunctionTool] = list(catalog.core_tools)
    seen = {tool.name for tool in tools}
    if tool_search_tool is not None and tool_search_tool.name not in seen:
        tools.append(tool_search_tool)
        seen.add(tool_search_tool.name)
    if discovery_state is not None:
        for name in discovery_state.names():
            if name in seen:
                continue
            tool = catalog.get_tool(name)
            if tool is None:
                continue
            tools.append(tool)
            seen.add(name)
    return ToolSet(tools=tools, preserve_order=True)


class ToolSearchTool(FunctionTool[Any]):
    """Model-facing tool that reveals deferred tools by natural-language query."""

    def __init__(
        self,
        index: ToolSearchIndex,
        discovery_state: DiscoveryState,
        *,
        max_results: int = DEFAULT_TOOL_SEARCH_MAX_RESULTS,
    ) -> None:
        super().__init__(
            name=TOOL_SEARCH_TOOL_NAME,
            description=(
                "Search the tools that are available for this run but not yet "
                "loaded. Describe the capability you need; matching tools are "
                "returned and become callable immediately. Call this before "
                "telling the user a capability is unavailable."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "Natural-language description of the tool "
                            "capability you need."
                        ),
                    },
                },
                "required": ["query"],
            },
            required_actions=(TOOL_SEARCH_ACTION,),
        )
        self.index = index
        self.discovery_state = discovery_state
        self.max_results = max_results

    async def call(self, context: Any = None, **kwargs: Any) -> str:
        """Search deferred tools and record the returned names.

        Args:
            context: Unused; discovery needs no agent context.
            **kwargs: Must contain ``query``.

        Returns:
            A JSON string with the query, matches, and match count.
        """
        query = str(kwargs.get("query") or "").strip()
        if not query:
            return json.dumps(
                {
                    "error": "Query parameter is empty.",
                    "query": "",
                    "matches": [],
                    "total_found": 0,
                },
                ensure_ascii=False,
            )
        matches = self.index.search(query, max_results=self.max_results)
        payload: list[dict[str, Any]] = []
        for tool, score in matches:
            self.discovery_state.add(tool.name)
            payload.append(
                {
                    "name": tool.name,
                    "description": tool.description,
                    "score": round(score, 2),
                }
            )
        return json.dumps(
            {"query": query, "matches": payload, "total_found": len(payload)},
            ensure_ascii=False,
        )
