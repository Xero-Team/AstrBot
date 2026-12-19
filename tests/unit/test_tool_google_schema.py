from copy import deepcopy

import pytest
from google.genai import types as genai_types

from astrbot.core.agent.tool import FunctionTool, ToolSet

_OPTIONAL_PARAMETERS = {
    "type": "object",
    "properties": {
        "category": {
            "anyOf": [{"type": "string"}, {"type": "null"}],
            "default": None,
        },
        "query": {
            "oneOf": [{"type": "string"}, {"type": "null"}],
            "default": None,
        },
        "period": {
            "type": ["string", "null"],
            "default": None,
        },
        "union": {
            "anyOf": [{"type": "string"}, {"type": "integer"}],
        },
        "nullable_union": {
            "anyOf": [
                {"type": "string"},
                {"type": "integer"},
                {"type": "null"},
            ],
        },
        "mixed_period": {
            "type": ["string", "integer", "null"],
            "default": None,
        },
        "filter": {
            "type": "object",
            "properties": {"q": {"type": "string"}},
            "default": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
            },
        },
        "tags": {
            "type": "array",
            "items": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
            },
        },
    },
}


def _optional_string_tool() -> FunctionTool:
    return FunctionTool(
        name="browse",
        description="Browse.",
        parameters=deepcopy(_OPTIONAL_PARAMETERS),
    )


def test_anthropic_schema_preserves_json_schema_constraints():
    tool = FunctionTool(
        name="browse",
        description="Browse.",
        parameters={
            "type": "object",
            "properties": {
                "item": {"$ref": "#/$defs/Item"},
                "count": {"type": "integer", "minimum": 1},
            },
            "$defs": {"Item": {"type": "object"}},
            "required": ["item"],
        },
    )

    schema = ToolSet([tool]).anthropic_schema()[0]["input_schema"]

    assert schema["type"] == "object"
    assert schema["properties"]["count"] == {"type": "integer", "minimum": 1}
    assert schema["$defs"] == {"Item": {"type": "object"}}
    assert schema["required"] == ["item"]


def test_anthropic_schema_rejects_non_object_root():
    tool = FunctionTool(
        name="bad",
        description="Bad.",
        parameters={"type": "array", "items": {"type": "string"}},
    )

    with pytest.raises(ValueError, match="object root"):
        ToolSet([tool]).anthropic_schema()


def test_google_schema_fills_missing_array_items_with_string_schema():
    tool = FunctionTool(
        name="search_sources",
        description="Search sources by UUID.",
        parameters={
            "type": "object",
            "properties": {
                "source_uuids": {
                    "type": "array",
                    "description": "Optional list of source UUIDs.",
                }
            },
            "required": ["source_uuids"],
        },
    )

    schema = ToolSet([tool]).google_schema()
    source_uuids = schema["function_declarations"][0]["parameters"]["properties"][
        "source_uuids"
    ]

    assert source_uuids["type"] == "array"
    assert source_uuids["items"] == {"type": "string"}


def test_google_schema_keeps_enums_only_on_string_fields():
    tool = FunctionTool(
        name="list_items",
        description="List items.",
        parameters={
            "type": "object",
            "properties": {
                "page_size": {
                    "type": "integer",
                    "description": "Items per page.",
                    "enum": [10, 20, 50],
                },
                "strict": {"type": "boolean", "enum": [True]},
                "order": {
                    "type": ["string", "null"],
                    "enum": ["asc", "desc", None],
                },
            },
        },
    )

    schema = ToolSet([tool]).google_schema()
    properties = schema["function_declarations"][0]["parameters"]["properties"]

    assert properties["page_size"] == {
        "type": "integer",
        "description": "Items per page.\nAllowed values: 10, 20, 50",
    }
    assert properties["strict"] == {
        "type": "boolean",
        "description": "Allowed values: true",
    }
    assert properties["order"] == {
        "type": "string",
        "enum": ["asc", "desc"],
        "nullable": True,
    }
    assert tool.parameters["properties"]["page_size"]["enum"] == [10, 20, 50]
    # The Gemini SDK rejects non-string enum values when the request is built.
    genai_types.Tool(function_declarations=schema["function_declarations"])


def test_openai_schema_sorts_tools_by_name_without_mutating_toolset_order():
    toolset = ToolSet(
        [
            FunctionTool(
                name="zebra",
                description="Zebra tool.",
                parameters={"type": "object", "properties": {}},
            ),
            FunctionTool(
                name="alpha",
                description="Alpha tool.",
                parameters={"type": "object", "properties": {}},
            ),
            FunctionTool(
                name="middle",
                description="Middle tool.",
                parameters={"type": "object", "properties": {}},
            ),
        ]
    )

    schema = toolset.openai_chat_completions_schema()

    assert [tool["function"]["name"] for tool in schema] == [
        "alpha",
        "middle",
        "zebra",
    ]
    assert [tool.name for tool in toolset.tools] == ["zebra", "alpha", "middle"]


def test_google_schema_flattens_optional_null_unions_without_mutating_parameters():
    tool = _optional_string_tool()
    original = deepcopy(tool.parameters)

    properties = ToolSet([tool]).google_schema()["function_declarations"][0][
        "parameters"
    ]["properties"]

    assert properties["category"] == {"type": "string", "nullable": True}
    assert properties["query"] == {"type": "string", "nullable": True}
    assert properties["period"] == {"type": "string", "nullable": True}
    assert properties["union"] == {"anyOf": [{"type": "string"}, {"type": "integer"}]}
    assert "type" not in properties["union"]
    assert properties["nullable_union"] == {
        "anyOf": [
            {"type": "string"},
            {"type": "integer"},
            {"type": "null"},
        ]
    }
    assert "nullable" not in properties["nullable_union"]
    assert properties["filter"] == {
        "type": "object",
        "properties": {"q": {"type": "string"}},
    }
    assert properties["tags"]["type"] == "array"
    assert properties["tags"]["items"] == {"type": "string", "nullable": True}
    assert tool.parameters == original


def test_openai_schema_keeps_json_schema_null_unions_by_default():
    tool = _optional_string_tool()

    properties = ToolSet([tool]).openai_chat_completions_schema()[0]["function"][
        "parameters"
    ]["properties"]

    assert properties["category"] == _OPTIONAL_PARAMETERS["properties"]["category"]
    assert properties["query"] == _OPTIONAL_PARAMETERS["properties"]["query"]
    assert properties["period"] == _OPTIONAL_PARAMETERS["properties"]["period"]
    assert properties["union"] == _OPTIONAL_PARAMETERS["properties"]["union"]


def test_openai_schema_flattens_null_unions_when_requested_without_mutating_parameters():
    tool = _optional_string_tool()
    original = deepcopy(tool.parameters)

    properties = ToolSet([tool]).openai_chat_completions_schema(
        flatten_null_unions=True
    )[0]["function"]["parameters"]["properties"]

    assert properties["category"]["type"] == "string"
    assert properties["category"]["nullable"] is True
    assert "anyOf" not in properties["category"]
    assert properties["query"]["type"] == "string"
    assert properties["query"]["nullable"] is True
    assert "oneOf" not in properties["query"]
    assert properties["period"] == {
        "type": "string",
        "default": None,
        "nullable": True,
    }
    assert properties["union"] == {"anyOf": [{"type": "string"}, {"type": "integer"}]}
    assert (
        properties["nullable_union"]
        == _OPTIONAL_PARAMETERS["properties"]["nullable_union"]
    )
    assert "nullable" not in properties["nullable_union"]
    assert (
        properties["mixed_period"] == _OPTIONAL_PARAMETERS["properties"]["mixed_period"]
    )
    assert properties["filter"]["default"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }
    assert properties["tags"]["items"] == {"type": "string", "nullable": True}
    assert tool.parameters == original


def test_flatten_null_unions_leaves_ref_and_nested_union_optionals_unmodified():
    parameters = {
        "type": "object",
        "properties": {
            "item": {
                "anyOf": [{"$ref": "#/$defs/Item"}, {"type": "null"}],
            },
            "nested_union": {
                "anyOf": [
                    {"anyOf": [{"type": "string"}, {"type": "integer"}]},
                    {"type": "null"},
                ],
            },
            "one_of_union": {
                "oneOf": [
                    {"oneOf": [{"type": "string"}, {"type": "integer"}]},
                    {"type": "null"},
                ],
            },
        },
        "$defs": {
            "Item": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
            }
        },
    }
    tool = FunctionTool(
        name="browse",
        description="Browse.",
        parameters=deepcopy(parameters),
    )

    properties = ToolSet([tool]).openai_chat_completions_schema(
        flatten_null_unions=True
    )[0]["function"]["parameters"]["properties"]

    assert properties["item"] == parameters["properties"]["item"]
    assert properties["nested_union"] == parameters["properties"]["nested_union"]
    assert properties["one_of_union"] == parameters["properties"]["one_of_union"]
    assert "nullable" not in properties["item"]
    assert "nullable" not in properties["nested_union"]
    assert "nullable" not in properties["one_of_union"]
    assert tool.parameters == parameters


def test_toolset_flattens_null_unions_for_active_tools():
    tool = _optional_string_tool()
    properties = ToolSet([tool]).openai_chat_completions_schema(
        flatten_null_unions=True
    )[0]["function"]["parameters"]["properties"]

    assert properties["category"]["type"] == "string"
    assert properties["category"]["nullable"] is True
    assert "anyOf" not in properties["category"]


def test_google_schema_keeps_object_node_with_required_any_of():
    tool = FunctionTool(
        name="demo_reminder_create",
        description="Create a reminder",
        parameters={
            "type": "object",
            "properties": {
                "schedule": {
                    "type": "object",
                    "properties": {"anchor": {"type": "string"}},
                },
                "message": {"type": "string"},
                "memo_id": {"type": "string"},
                "expected_memo_revision": {"type": "integer"},
                "note": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            },
            "required": [],
            "anyOf": [
                {"required": ["schedule", "message"]},
                {"required": ["memo_id", "expected_memo_revision"]},
            ],
        },
    )

    schema = ToolSet([tool]).google_schema()
    parameters = schema["function_declarations"][0]["parameters"]

    assert "anyOf" not in parameters
    assert parameters["type"] == "object"
    assert set(parameters["properties"]) == {
        "schedule",
        "message",
        "memo_id",
        "expected_memo_revision",
        "note",
    }
    assert parameters["properties"]["schedule"]["properties"] == {
        "anchor": {"type": "string"}
    }
    assert parameters["description"] == (
        "Required fields: one of [schedule, message] or "
        "[memo_id, expected_memo_revision]"
    )
    # The fork flattens Optional[string] unions to a nullable string first.
    assert parameters["properties"]["note"] == {"type": "string", "nullable": True}
    assert "anyOf" in tool.parameters
    genai_types.Tool(function_declarations=schema["function_declarations"])


def test_google_schema_handles_anyof_union_and_nullable_or_untyped_objects():
    tool = FunctionTool(
        name="complex_object_anyof",
        description="Test Sourcery edge cases.",
        parameters={
            "properties": {
                "scalar_union": {
                    "properties": {"ignored": {"type": "string"}},
                    "anyOf": [{"type": "string"}, {"type": "null"}],
                },
                "nullable_obj": {
                    "type": ["object", "null"],
                    "properties": {"id": {"type": "string"}},
                    "anyOf": [{"required": ["id"]}],
                },
            },
            "anyOf": [{"required": ["scalar_union"]}, {"required": ["nullable_obj"]}],
        },
    )

    schema = ToolSet([tool]).google_schema()
    parameters = schema["function_declarations"][0]["parameters"]

    assert parameters["type"] == "object"
    assert parameters["properties"]["scalar_union"]["type"] == "string"
    assert parameters["properties"]["scalar_union"]["nullable"] is True
    assert parameters["properties"]["nullable_obj"]["type"] == "object"
    assert parameters["properties"]["nullable_obj"]["nullable"] is True
    genai_types.Tool(function_declarations=schema["function_declarations"])
