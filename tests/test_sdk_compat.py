"""Regression tests for the MCP Python SDK 1.x / 2.x compatibility layer.

The MCP Python SDK 2.0 removed the decorator registration API that this
integration was written against. On Home Assistant 2026.11 -- which ships
``mcp==2.3.0`` -- ``@server.list_prompts()`` raises
``AttributeError: 'Server' object has no attribute 'list_prompts'``, the
WebSocket transport task dies, and the Xiaozhi endpoint shows "未连接"
(not connected).

These tests load ``sdk_compat`` standalone against a fake ``mcp`` package, so
they exercise both SDK generations without either SDK being installed. Both
shapes are asserted:

* **1.x** -- the decorator factories register the plain handler functions.
* **2.x** -- ``add_request_handler`` is called with the spec method names and
  wrappers that adapt ``(ctx, params)`` handlers to the result models.
"""

import importlib.util
import sys
from pathlib import Path

import pytest


MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "ws_mcp_server"
    / "sdk_compat.py"
)


class _Simple:
    """Minimal stand-in for a pydantic model: stores kwargs as attributes."""

    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)

    def __eq__(self, other):
        return type(self) is type(other) and vars(self) == vars(other)

    def __repr__(self):
        return f"{type(self).__name__}({vars(self)!r})"


def _build_fake_types(with_adapter=True):
    """Build a fake ``mcp.types`` module."""

    class TextContent(_Simple):
        pass

    class Prompt(_Simple):
        pass

    class PromptMessage(_Simple):
        pass

    class GetPromptResult(_Simple):
        pass

    class ListPromptsResult(_Simple):
        pass

    class Tool(_Simple):
        pass

    class ListToolsResult(_Simple):
        pass

    class CallToolResult(_Simple):
        def __init__(self, **kwargs):
            kwargs.setdefault("is_error", False)
            super().__init__(**kwargs)

    class PaginatedRequestParams(_Simple):
        pass

    class GetPromptRequestParams(_Simple):
        pass

    class CallToolRequestParams(_Simple):
        pass

    class _RootModel:
        """Stands in for the 1.x root-model JSONRPCMessage."""

        def __init__(self, payload):
            self.payload = payload

        @classmethod
        def model_validate(cls, payload):
            return cls(payload)

        def model_dump_json(self, **_kwargs):
            return '{"jsonrpc": "2.0", "method": "tools/list"}'

    types_module = type(sys)("mcp.types")
    for name, value in {
        "TextContent": TextContent,
        "Prompt": Prompt,
        "PromptMessage": PromptMessage,
        "GetPromptResult": GetPromptResult,
        "ListPromptsResult": ListPromptsResult,
        "Tool": Tool,
        "ListToolsResult": ListToolsResult,
        "CallToolResult": CallToolResult,
        "PaginatedRequestParams": PaginatedRequestParams,
        "GetPromptRequestParams": GetPromptRequestParams,
        "CallToolRequestParams": CallToolRequestParams,
        "JSONRPCMessage": _RootModel,
    }.items():
        setattr(types_module, name, value)

    if with_adapter:

        class _Adapter:
            def validate_python(self, payload):
                return ("adapted", payload)

        types_module.jsonrpc_message_adapter = _Adapter()

    return types_module


class _Server1x:
    """Stands in for the 1.x Server: decorator factories on the class."""

    def __init__(self, name):
        self.name = name
        self.registered = {}

    def list_prompts(self):
        def decorator(func):
            self.registered["prompts/list"] = func
            return func

        return decorator

    def get_prompt(self):
        def decorator(func):
            self.registered["prompts/get"] = func
            return func

        return decorator

    def list_tools(self):
        def decorator(func):
            self.registered["tools/list"] = func
            return func

        return decorator

    def call_tool(self):
        def decorator(func):
            self.registered["tools/call"] = func
            return func

        return decorator


class _Server2x:
    """Stands in for the 2.x Server: only add_request_handler exists."""

    def __init__(self, name):
        self.name = name
        self.registered = {}

    def add_request_handler(self, method, params_type, handler):
        self.registered[method] = {"params_type": params_type, "handler": handler}


def _load_sdk_compat(monkeypatch, generation, with_adapter=True):
    """Load sdk_compat against a fake mcp package for one SDK generation."""
    server_cls = _Server1x if generation == 1 else _Server2x
    types_module = _build_fake_types(with_adapter=with_adapter)

    mcp_module = type(sys)("mcp")
    mcp_module.types = types_module

    server_module = type(sys)("mcp.server")
    server_module.Server = server_cls

    monkeypatch.setitem(sys.modules, "mcp", mcp_module)
    monkeypatch.setitem(sys.modules, "mcp.types", types_module)
    monkeypatch.setitem(sys.modules, "mcp.server", server_module)
    monkeypatch.delitem(sys.modules, "sdk_compat", raising=False)

    spec = importlib.util.spec_from_file_location("sdk_compat", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["sdk_compat"] = module
    spec.loader.exec_module(module)
    module._fake_types = types_module
    return module


@pytest.fixture
def sdk1(monkeypatch):
    """sdk_compat loaded against a 1.x-shaped Server.

    1.x has no ``jsonrpc_message_adapter``; ``JSONRPCMessage`` is a root model.
    """
    return _load_sdk_compat(monkeypatch, generation=1, with_adapter=False)


@pytest.fixture
def sdk2(monkeypatch):
    """sdk_compat loaded against a 2.x-shaped Server."""
    return _load_sdk_compat(monkeypatch, generation=2)


def _handlers(module):
    """Build the four era-neutral handlers and record what they return."""

    async def list_prompts():
        return [module._fake_types.Prompt(name="assist", description="d")]

    async def get_prompt(name, arguments):
        return module._fake_types.GetPromptResult(
            description=name, messages=[arguments]
        )

    async def list_tools():
        return [module._fake_types.Tool(name="intent__HassTurnOn")]

    async def call_tool(name, arguments):
        return [module._fake_types.TextContent(type="text", text=f"{name}:{arguments}")]

    return list_prompts, get_prompt, list_tools, call_tool


def test_generation_is_detected_from_class_surface(sdk1, sdk2):
    """The SDK generation is decided by Server.call_tool existing on the class."""
    assert sdk1.SDK_GENERATION == 1
    assert sdk2.SDK_GENERATION == 2


def test_1x_registers_decorator_factories(sdk1):
    """On 1.x the decorator factories receive the plain handlers unchanged."""
    list_prompts, get_prompt, list_tools, call_tool = _handlers(sdk1)
    server = sdk1.new_server("home-assistant")

    sdk1.register_prompts(server, list_prompts, get_prompt)
    sdk1.register_tools(server, list_tools, call_tool)

    assert server.registered["prompts/list"] is list_prompts
    assert server.registered["prompts/get"] is get_prompt
    assert server.registered["tools/list"] is list_tools
    assert server.registered["tools/call"] is call_tool


def test_2x_registers_request_handlers(sdk2):
    """On 2.x handlers go through add_request_handler with the spec methods."""
    list_prompts, get_prompt, list_tools, call_tool = _handlers(sdk2)
    server = sdk2.new_server("home-assistant")

    sdk2.register_prompts(server, list_prompts, get_prompt)
    sdk2.register_tools(server, list_tools, call_tool)

    assert set(server.registered) == {
        "prompts/list",
        "prompts/get",
        "tools/list",
        "tools/call",
    }
    assert (
        server.registered["tools/call"]["params_type"]
        is sdk2._fake_types.CallToolRequestParams
    )
    assert (
        server.registered["tools/list"]["params_type"]
        is sdk2._fake_types.PaginatedRequestParams
    )


@pytest.mark.asyncio
async def test_2x_list_handlers_return_result_models(sdk2):
    """2.x list handlers must wrap the bare list in a result model."""
    list_prompts, get_prompt, list_tools, call_tool = _handlers(sdk2)
    server = sdk2.new_server("home-assistant")
    sdk2.register_prompts(server, list_prompts, get_prompt)
    sdk2.register_tools(server, list_tools, call_tool)

    prompts_result = await server.registered["prompts/list"]["handler"](None, None)
    tools_result = await server.registered["tools/list"]["handler"](None, None)

    assert isinstance(prompts_result, sdk2._fake_types.ListPromptsResult)
    assert [p.name for p in prompts_result.prompts] == ["assist"]
    assert isinstance(tools_result, sdk2._fake_types.ListToolsResult)
    assert [t.name for t in tools_result.tools] == ["intent__HassTurnOn"]


@pytest.mark.asyncio
async def test_2x_call_tool_unpacks_params(sdk2):
    """The 2.x call_tool wrapper adapts params to (name, arguments)."""
    list_prompts, get_prompt, list_tools, call_tool = _handlers(sdk2)
    server = sdk2.new_server("home-assistant")
    sdk2.register_tools(server, list_tools, call_tool)

    result = await server.registered["tools/call"]["handler"](
        None,
        sdk2._fake_types.CallToolRequestParams(
            name="intent__HassTurnOn", arguments={"name": "灯"}
        ),
    )

    assert isinstance(result, sdk2._fake_types.CallToolResult)
    assert result.is_error is False
    assert result.content[0].text == "intent__HassTurnOn:{'name': '灯'}"


@pytest.mark.asyncio
async def test_2x_call_tool_tolerates_missing_arguments(sdk2):
    """2.x declares arguments optional; the wrapper supplies an empty dict."""
    list_prompts, get_prompt, list_tools, call_tool = _handlers(sdk2)
    server = sdk2.new_server("home-assistant")
    sdk2.register_tools(server, list_tools, call_tool)

    result = await server.registered["tools/call"]["handler"](
        None,
        sdk2._fake_types.CallToolRequestParams(name="x", arguments=None),
    )

    assert result.content[0].text == "x:{}"


@pytest.mark.asyncio
async def test_2x_get_prompt_unpacks_name_and_arguments(sdk2):
    """The 2.x get_prompt wrapper adapts params to (name, arguments)."""
    list_prompts, get_prompt, list_tools, call_tool = _handlers(sdk2)
    server = sdk2.new_server("home-assistant")
    sdk2.register_prompts(server, list_prompts, get_prompt)

    result = await server.registered["prompts/get"]["handler"](
        None,
        sdk2._fake_types.GetPromptRequestParams(name="assist", arguments={"a": "b"}),
    )

    assert result.description == "assist"
    assert result.messages == [{"a": "b"}]


@pytest.mark.asyncio
async def test_1x_handlers_stay_callable_directly(sdk1):
    """On 1.x the registered handlers keep their original signatures."""
    list_prompts, get_prompt, list_tools, call_tool = _handlers(sdk1)
    server = sdk1.new_server("home-assistant")
    sdk1.register_tools(server, list_tools, call_tool)

    assert await server.registered["tools/list"]() == [
        sdk1._fake_types.Tool(name="intent__HassTurnOn")
    ]
    assert (
        await server.registered["tools/call"]("t", {"a": 1})
    )[0].text == "t:{'a': 1}"


def test_decode_prefers_adapter_when_present(sdk2):
    """2.x exposes jsonrpc_message_adapter, which decode_message must use."""
    message = sdk2.decode_message({"jsonrpc": "2.0", "method": "tools/list"})

    assert message[0] == "adapted"


def test_decode_falls_back_to_root_model(sdk1):
    """1.x has no adapter; JSONRPCMessage is a root model with model_validate."""
    message = sdk1.decode_message({"jsonrpc": "2.0", "method": "tools/list"})

    assert message.payload == {"jsonrpc": "2.0", "method": "tools/list"}


def test_decode_without_adapter_uses_root_model_even_on_2x(monkeypatch):
    """A 2.x-shaped SDK without the adapter still decodes via model_validate."""
    module = _load_sdk_compat(monkeypatch, generation=2, with_adapter=False)

    message = module.decode_message({"jsonrpc": "2.0", "method": "tools/list"})

    assert message.payload == {"jsonrpc": "2.0", "method": "tools/list"}


def test_encode_uses_model_dump_json(sdk1):
    """encode_message is the single place that serializes to the wire."""
    message = sdk1.decode_message({"jsonrpc": "2.0", "method": "tools/list"})

    assert sdk1.encode_message(message) == '{"jsonrpc": "2.0", "method": "tools/list"}'
