import copy
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from functools import lru_cache
from typing import Any, Literal, TypeVar

import jsonschema
from jsonschema.exceptions import best_match
from pydantic import Field, model_validator
from pydantic.dataclasses import dataclass

from astrbot.core.message.message_event_result import MessageEventResult

from .mcp_wire_types import CallToolResult
from .message import Message

TContext = TypeVar("TContext", default=Any)

ParametersType = dict[str, Any]
ToolExecResult = str | CallToolResult
ToolParallelPolicy = Literal["unknown", "safe", "serial", "blocked"]

# Tool sets and permission wrappers revalidate the same schemas on every turn.
# Reuse the fixed meta-schema, never a plugin's tool or permission decision.
_PARAMETERS_VALIDATOR = jsonschema.Draft202012Validator(
    jsonschema.Draft202012Validator.META_SCHEMA
)


def _plain_json(value: object) -> bool:
    """Check whether a schema can be cached without coercing Python values.

    Args:
        value: A parameter schema or a nested member.

    Returns:
        True for plain JSON types. Tuples and non-string keys, for example,
        would collide with lists and strings after JSON encoding.
    """
    if type(value) is dict:
        return all(type(k) is str and _plain_json(v) for k, v in value.items())
    if type(value) is list:
        return all(map(_plain_json, value))
    return type(value) in (str, int, float, bool, type(None))


# Keep at most 4 MiB of encoded schemas even with many distinct plugins.
@lru_cache(maxsize=1024)
def _valid_parameters(encoded: bytes) -> bool:
    """Check an immutable, size-limited schema snapshot.

    Args:
        encoded: Exact JSON of the current parameters, including nested values.

    Returns:
        Whether the snapshot conforms to the tool parameter meta-schema.
    """
    return _PARAMETERS_VALIDATOR.is_valid(json.loads(encoded))


def get_tool_id(tool: Any) -> str:
    """Return a stable identity for an installed runtime tool.

    Tool names are not stable enough for persisted policy: plugins and MCP
    servers can replace a same-named tool between runtime generations.
    """
    server_name = getattr(tool, "mcp_server_name", None)
    if isinstance(server_name, str) and server_name:
        original_name = getattr(tool, "mcp_tool_name", tool.name)
        return f"mcp:{server_name}:{original_name}"

    handler_module_path = getattr(tool, "handler_module_path", None)
    if isinstance(handler_module_path, str) and handler_module_path:
        return f"plugin:{handler_module_path}:{tool.name}"

    wrapped = getattr(tool, "_wrapped", None)
    if wrapped is not None and wrapped is not tool:
        return get_tool_id(wrapped)

    tool_type = type(tool)
    return f"builtin:{tool_type.__module__}.{tool_type.__qualname__}:{tool.name}"


def get_parallel_blocked_reason(tool: Any) -> str | None:
    """Return why a tool cannot be enabled for concurrent execution."""
    if not getattr(tool, "active", True):
        return "Tool is inactive."
    wrapped = getattr(tool, "_wrapped", None)
    if wrapped is not None and wrapped is not tool:
        return get_parallel_blocked_reason(wrapped)
    if type(tool).__name__ == "HandoffTool":
        return "Handoff tools manage nested agent state and remain serial."
    if getattr(tool, "is_background_task", False):
        return "Background tools outlive the current call and remain serial."
    if getattr(tool, "name", None) == "send_message_to_user":
        return "Direct-send tools have side effects and remain serial."
    if (
        not getattr(tool, "handler_module_path", None)
        and not getattr(tool, "mcp_server_name", None)
        and not type(tool).__module__.startswith("astrbot.")
    ):
        return "The tool source could not be verified."
    policy = getattr(tool, "parallel_policy", "unknown")
    if policy == "blocked":
        return "The tool explicitly disallows parallel execution."
    if policy == "serial":
        return "The tool explicitly requires serial execution."
    return None


_JSON_SCHEMA_INSTANCE_KEYS = frozenset(
    {"const", "default", "enum", "example", "examples"}
)


def _is_json_schema_null_node(node: Any) -> bool:
    """Return whether a JSON Schema node is a dedicated null type."""
    if not isinstance(node, dict):
        return False
    node_type = node.get("type")
    if node_type == "null":
        return True
    return (
        isinstance(node_type, list)
        and bool(node_type)
        and all(item == "null" for item in node_type)
    )


def _collapse_null_union_key(schema: dict[str, Any], union_key: str) -> None:
    """Flatten ``anyOf``/``oneOf`` null unions onto a sibling ``type`` when possible."""
    branches = schema.get(union_key)
    if not isinstance(branches, list):
        return
    non_null = [branch for branch in branches if not _is_json_schema_null_node(branch)]
    # Gemini rejects sibling fields next to anyOf/oneOf. Only Optional[T] can
    # become {type: T, nullable: true}; leave remaining unions untouched.
    if (
        len(non_null) != 1
        or len(non_null) == len(branches)
        or not isinstance(non_null[0], dict)
    ):
        return
    remaining = non_null[0]
    remaining_type = remaining.get("type")
    if (
        not isinstance(remaining_type, str)
        or remaining_type == "null"
        or "anyOf" in remaining
        or "oneOf" in remaining
    ):
        return
    del schema[union_key]
    schema.update(remaining)
    schema["nullable"] = True


def _flatten_json_schema_null_unions(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a copy whose Optional[T] nodes have a sibling type for Gemini.

    Gemini FunctionDeclaration Schema is an OpenAPI 3.0 subset: each node
    needs ``type``, and ``type: "null"`` is not allowed. Pydantic/FastMCP emit
    ``Optional[T]`` as ``anyOf``/``oneOf``/type-list null unions. Collapse
    those to ``{type: T, nullable: true}`` when exactly one non-null branch
    remains. Leave remaining non-null unions unchanged.

    Args:
        schema: A JSON Schema object, typically a tool ``parameters`` dict.

    Returns:
        A new schema tree. The input is not mutated.
    """

    def flatten(node: Any) -> Any:
        if isinstance(node, list):
            return [flatten(item) for item in node]
        if not isinstance(node, dict):
            return node
        result = {}
        for key, value in node.items():
            if key in _JSON_SCHEMA_INSTANCE_KEYS:
                result[key] = copy.deepcopy(value)
            else:
                result[key] = flatten(value)
        for union_key in ("anyOf", "oneOf"):
            _collapse_null_union_key(result, union_key)
        origin_type = result.get("type")
        if isinstance(origin_type, list) and "null" in origin_type:
            non_null = [item for item in origin_type if item != "null"]
            if len(non_null) == 1:
                result["type"] = non_null[0]
                result["nullable"] = True
        return result

    return flatten(schema)


@dataclass
class ToolSchema:
    """A class representing the schema of a tool for function calling."""

    name: str
    """The name of the tool."""

    description: str
    """The description of the tool."""

    parameters: ParametersType
    """The parameters of the tool, in JSON Schema format."""

    @model_validator(mode="after")
    def validate_parameters(self) -> ToolSchema:
        try:
            if _plain_json(self.parameters):
                encoded = json.dumps(
                    self.parameters,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                if len(encoded) <= 4096 and _valid_parameters(encoded):
                    return self
        except ValueError, RecursionError, OverflowError:
            # Non-finite numbers and other non-JSON values use the original object.
            pass
        # Preserve jsonschema.validate's error selection and original instance.
        error = best_match(_PARAMETERS_VALIDATOR.iter_errors(self.parameters))
        if error is not None:
            raise error
        return self


@dataclass
class FunctionTool[TContext](ToolSchema):
    """A callable tool, for function calling."""

    handler: (
        Callable[..., Awaitable[str | None] | AsyncGenerator[MessageEventResult]] | None
    ) = None
    """a callable that implements the tool's functionality. It should be an async function."""

    handler_module_path: str | None = None
    """
    The module path of the handler function. This is empty when the origin is mcp.
    This field must be retained, as the handler will be wrapped in functools.partial during initialization,
    causing the handler's __module__ to be functools
    """
    active: bool = True
    """
    Whether the tool is active. This field is a special field for AstrBot.
    You can ignore it when integrating with other frameworks.
    """
    is_background_task: bool = False
    """
    Declare this tool as a background task. Background tasks return immediately
    with a task identifier while the real work continues asynchronously.
    """
    parallel_policy: ToolParallelPolicy = "unknown"
    """Whether this tool is suitable for concurrent execution.

    ``unknown`` is the conservative default. Runtime policy still requires
    explicit administrator opt-in, and hard-blocked tool types cannot be
    enabled through configuration.
    """

    required_actions: tuple[str, ...] = ()
    """Actions required at the shared execution boundary.

    Tool declarations must select an explicit capability. The executor adds
    execution-near classifications for sensitive builtin tool families. An
    undeclared third-party tool is denied at the execution boundary.
    """

    def __repr__(self) -> str:
        return (
            "FunctionTool("
            f"name={self.name}, parameters={self.parameters}, "
            f"description={self.description})"
        )

    async def call(
        self, context: ContextWrapper[TContext], **kwargs: Any
    ) -> ToolExecResult:
        """Run the tool with the given arguments. The handler field has priority."""
        raise NotImplementedError(
            "FunctionTool.call() must be implemented by subclasses or set a handler."
        )


@dataclass
class ToolSet:
    """A set of function tools that can be used in function calling.

    This class provides methods to add, remove, and retrieve tools, as well as
    convert the tools to different API formats (OpenAI, Anthropic, Google GenAI).
    """

    tools: list[FunctionTool] = Field(default_factory=list)
    # Discovery-assembled sets carry a stable prefix order: newly revealed
    # tools append after the fixed core and the discovery tool. Provider
    # schemas must serialize that order instead of re-sorting by name.
    preserve_order: bool = False

    def _schema_tools(self) -> list[FunctionTool]:
        """Return the tools in the order provider serializers emit them."""
        if self.preserve_order:
            return list(self.tools)
        return sorted(self.tools, key=lambda tool: tool.name)

    def empty(self) -> bool:
        """Check if the tool set is empty."""
        return len(self.tools) == 0

    def add_tool(self, tool: FunctionTool) -> None:
        """Add a tool to the set.

        If a tool with the same name already exists:
        - Prefer the one that is active (active=True)
        - If both have the same active state, use the new one (overwrite)
        """
        for i, existing_tool in enumerate(self.tools):
            if existing_tool.name == tool.name:
                if tool.active or not existing_tool.active:
                    self.tools[i] = tool
                return
        self.tools.append(tool)

    def remove_tool(self, name: str) -> None:
        """Remove a tool by its name."""
        self.tools = [tool for tool in self.tools if tool.name != name]

    def get_tool(self, name: str) -> FunctionTool | None:
        """Get a tool by its name."""
        for tool in self.tools:
            if tool.name == name:
                return tool
        return None

    def get_light_tool_set(self) -> ToolSet:
        """Return a light tool set with only name/description."""
        light_tools = []
        for tool in self.tools:
            if not tool.active:
                continue
            light_params = {
                "type": "object",
                "properties": {},
            }
            light_tools.append(
                FunctionTool(
                    name=tool.name,
                    parameters=light_params,
                    description=tool.description,
                    handler=None,
                    parallel_policy=tool.parallel_policy,
                )
            )
        return ToolSet(light_tools)

    def get_param_only_tool_set(self) -> ToolSet:
        """Return a tool set with name/parameters only (no description)."""
        param_tools = []
        for tool in self.tools:
            if not tool.active:
                continue
            params = (
                copy.deepcopy(tool.parameters)
                if tool.parameters
                else {"type": "object", "properties": {}}
            )
            param_tools.append(
                FunctionTool(
                    name=tool.name,
                    parameters=params,
                    description="",
                    handler=None,
                    parallel_policy=tool.parallel_policy,
                )
            )
        return ToolSet(param_tools)

    def openai_chat_completions_schema(
        self,
        omit_empty_parameter_field: bool = False,
        *,
        flatten_null_unions: bool = False,
    ) -> list[dict]:
        """Convert tools to the Chat Completions function-tool format."""
        result = []
        # Stable ordering preserves prompt-cache prefixes for compatible providers.
        for tool in self._schema_tools():
            func_def = {"type": "function", "function": {"name": tool.name}}
            if tool.description:
                func_def["function"]["description"] = tool.description

            if tool.parameters is not None:
                if (
                    tool.parameters and tool.parameters.get("properties")
                ) or not omit_empty_parameter_field:
                    parameters = tool.parameters
                    if flatten_null_unions:
                        parameters = _flatten_json_schema_null_unions(parameters)
                    func_def["function"]["parameters"] = parameters

            result.append(func_def)
        return result

    def openai_responses_schema(self) -> list[dict]:
        """Convert tools to the flat Responses function-tool format.

        Do not rewrite a plugin's JSON Schema to force strict mode. In
        particular, changing optional properties into required ones changes a
        tool's public contract. Responses can negotiate strict mode itself and
        falls back to non-strict tool calling when a schema is incompatible.
        """
        result: list[dict] = []
        for tool in self._schema_tools():
            item: dict[str, Any] = {"type": "function", "name": tool.name}
            if tool.description:
                item["description"] = tool.description
            item["parameters"] = copy.deepcopy(
                tool.parameters or {"type": "object", "properties": {}}
            )
            result.append(item)
        return result

    def anthropic_schema(self) -> list[dict]:
        """Convert tools to Anthropic API format.

        Returns:
            Tool definitions with object input schemas.

        Raises:
            ValueError: If a tool explicitly declares a non-object root type.
        """
        result = []
        for tool in self._schema_tools():
            input_schema: dict[str, Any] = {"type": "object"}
            if tool.parameters:
                if tool.parameters.get("type", "object") != "object":
                    raise ValueError(
                        f"Anthropic tool '{tool.name}' input schema must have an object root."
                    )
                # Preserve reference targets and all other JSON Schema constraints.
                input_schema.update(copy.deepcopy(tool.parameters))
                input_schema.setdefault("properties", {})
                input_schema.setdefault("required", [])
            tool_def = {"name": tool.name, "input_schema": input_schema}
            if tool.description:
                tool_def["description"] = tool.description
            result.append(tool_def)
        return result

    def google_schema(self) -> dict:
        """Convert tools to Google GenAI API format."""

        def convert_schema(schema: dict) -> dict:
            """Convert schema to Gemini API format."""
            supported_types = {
                "string",
                "number",
                "integer",
                "boolean",
                "array",
                "object",
                "null",
            }
            supported_formats = {
                "string": {"enum", "date-time"},
                "integer": {"int32", "int64"},
                "number": {"float", "double"},
            }

            origin_type = schema.get("type")
            has_object_type = (
                "object" in origin_type
                if isinstance(origin_type, list)
                else origin_type == "object"
            )
            any_of = schema.get("anyOf")
            has_non_object_anyof = isinstance(any_of, list) and any(
                isinstance(b, dict)
                and b.get("type") not in (None, "object")
                and "properties" not in b
                for b in any_of
            )
            is_object_node = has_object_type or (
                origin_type is None
                and "properties" in schema
                and not has_non_object_anyof
            )

            # A plain union such as {"anyOf": [{"type": "string"}, {"type": "null"}]}
            # maps to Gemini's any_of. An anyOf on an object node (e.g. "either
            # these or those fields are required") is handled below instead, so
            # the node keeps its type and properties.
            if "anyOf" in schema and not is_object_node:
                return {"anyOf": [convert_schema(s) for s in schema["anyOf"]]}

            result = {}

            # Avoid side effects by not modifying the original schema
            target_type = origin_type
            is_nullable_type_list = (
                isinstance(origin_type, list) and "null" in origin_type
            )

            # Compatibility fix: Gemini API expects 'type' to be a string (enum),
            # but standard JSON Schema (MCP) allows lists (e.g. ["string", "null"]).
            # We fallback to the first non-null type.
            if isinstance(origin_type, list):
                target_type = next((t for t in origin_type if t != "null"), "null")
            elif target_type is None and is_object_node:
                target_type = "object"

            if target_type in supported_types:
                result["type"] = target_type
                if "format" in schema and schema["format"] in supported_formats.get(
                    result["type"],
                    set(),
                ):
                    result["format"] = schema["format"]
            else:
                if "properties" in schema:
                    result["type"] = "object"
                elif "items" in schema:
                    result["type"] = "array"
                else:
                    result["type"] = "string"

            support_fields = {
                "title",
                "description",
                "enum",
                "minimum",
                "maximum",
                "maxItems",
                "minItems",
                "nullable",
                "required",
            }
            result.update({k: schema[k] for k in support_fields if k in schema})
            if is_nullable_type_list:
                result["nullable"] = True

            # Gemini only accepts string enums ("enum: only allowed for STRING
            # type"). Other fields keep their type, so the model still sends
            # e.g. an integer, and list the allowed values in the description.
            if "enum" in result:
                enum = result.pop("enum")
                values = [v for v in enum if v is not None]
                if None in enum:
                    result["nullable"] = True
                if result["type"] == "string":
                    result["enum"] = [
                        v if isinstance(v, str) else json.dumps(v) for v in values
                    ]
                else:
                    allowed = ", ".join(json.dumps(v) for v in values)
                    description = result.get("description", "")
                    result["description"] = (
                        f"{description}\nAllowed values: {allowed}".strip()
                    )

            # Gemini only allows any_of as the sole field of a schema node, and
            # tool parameters must be an OBJECT, so required-field combinations
            # from an object-level anyOf are listed in the description instead.
            if "anyOf" in schema:
                groups = [
                    "[" + ", ".join(branch["required"]) + "]"
                    for branch in schema["anyOf"]
                    if isinstance(branch, dict) and branch.get("required")
                ]
                if groups:
                    description = result.get("description", "")
                    result["description"] = (
                        f"{description}\nRequired fields: one of " + " or ".join(groups)
                    ).strip()

            if "properties" in schema:
                properties = {}
                for key, value in schema["properties"].items():
                    prop_value = convert_schema(value)
                    if "default" in prop_value:
                        del prop_value["default"]
                    # see #5217
                    if "additionalProperties" in prop_value:
                        del prop_value["additionalProperties"]
                    properties[key] = prop_value

                if properties:
                    result["properties"] = properties

            if target_type == "array":
                items_schema = schema.get("items")
                if isinstance(items_schema, dict):
                    result["items"] = convert_schema(items_schema)
                else:
                    # Gemini requires array schemas to include an `items` schema.
                    # JSON Schema allows omitting it, so fall back to a permissive
                    # string item schema instead of emitting an invalid declaration.
                    result["items"] = {"type": "string"}

            return result

        tools = []
        for tool in self._schema_tools():
            d: dict[str, Any] = {"name": tool.name}
            if tool.description:
                d["description"] = tool.description
            if tool.parameters:
                d["parameters"] = convert_schema(
                    _flatten_json_schema_null_unions(tool.parameters)
                )
            tools.append(d)

        declarations = {}
        if tools:
            declarations["function_declarations"] = tools
        return declarations

    def names(self) -> list[str]:
        """获取所有工具的名称列表"""
        return [tool.name for tool in self.tools]

    def estimate_token_count(self) -> int:
        """Estimate the fixed context tokens of this tool schema set."""
        from .context.token_counter import EstimateTokenCounter

        return EstimateTokenCounter().estimate_tool_schema_tokens(self.tools)

    def merge(self, other: ToolSet) -> None:
        """Merge another ToolSet into this one."""
        for tool in other.tools:
            self.add_tool(tool)

    def __len__(self) -> int:
        return len(self.tools)

    def __bool__(self) -> bool:
        return len(self.tools) > 0

    def __iter__(self):
        return iter(self.tools)

    def __repr__(self) -> str:
        return f"ToolSet(tools={self.tools})"


@dataclass
class ContextWrapper[TContext]:
    """A context for running an agent, which can be used to pass additional data or state."""

    context: TContext
    messages: list[Message] = Field(default_factory=list)
    """This field stores the llm message context for the agent run, agent runners will maintain this field automatically."""
    tool_call_timeout: int = 120  # Default tool call timeout in seconds
    tools: ToolSet | None = None
    """The executable tools available to this run."""
    tool_tasks: bool = False
    """Whether a tool outliving ``tool_call_timeout`` is handed over as a task.

    Only runs that offer ``astrbot_tool_task`` set this. Everywhere else a
    timed-out tool is stopped and reported as a timeout error, because the
    model would be reminded to use a tool its catalog does not have.
    """
