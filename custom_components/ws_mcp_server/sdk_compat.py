"""Compatibility layer across the two MCP Python SDK server APIs.

The MCP Python SDK changed its server API completely in 2.0. This integration
was written against the 1.x API, which Home Assistant shipped until
``mcp_server`` moved to ``mcp==2.3.0``; the module therefore has to work with
either generation, because the installed version is decided by Home Assistant:

* **1.x** -- ``Server`` exposes decorator factories. ``@server.list_tools()``
  registers a zero-argument coroutine that returns a bare ``list[types.Tool]``,
  and ``@server.call_tool()`` registers ``(name, arguments) ->
  Sequence[types.TextContent]``. ``types.JSONRPCMessage`` is a *root model*, so
  wire data is decoded with ``types.JSONRPCMessage.model_validate(...)``.

* **2.x** -- the decorators are gone (accessing them raises
  ``AttributeError: 'Server' object has no attribute 'list_prompts'``, which is
  the failure that surfaced as "MCP 未连接"). Handlers are registered through
  ``Server.add_request_handler(method, params_type, handler)``, each handler
  receives ``(ctx, params)`` and must return the *result model*
  (``ListToolsResult``/``CallToolResult``) rather than a bare value.
  ``types.JSONRPCMessage`` became a plain union alias with no ``model_validate``,
  so wire data is decoded with ``types.jsonrpc_message_adapter``.

:func:`new_server`, :func:`register_prompts`, :func:`register_tools`,
:func:`decode_message` and :func:`encode_message` hide that split, so the rest
of the integration writes one set of era-neutral handlers.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from mcp import types
from mcp.server import Server

_LOGGER = logging.getLogger(__name__)

__all__ = [
    "SDK_GENERATION",
    "decode_message",
    "encode_message",
    "new_server",
    "register_prompts",
    "register_tools",
]

#: ``1`` for the decorator API, ``2`` for the request-handler registry.
#:
#: ``Server.call_tool`` is the discriminator: 1.x defines it as a decorator
#: factory on the class, 2.x removed it entirely. Probing the class (not an
#: instance) keeps this a constant rather than per-call introspection.
SDK_GENERATION = 1 if hasattr(Server, "call_tool") else 2

ListPromptsHandler = Callable[[], Awaitable[list[types.Prompt]]]
GetPromptHandler = Callable[
    [str, dict[str, str] | None], Awaitable[types.GetPromptResult]
]
ListToolsHandler = Callable[[], Awaitable[list[types.Tool]]]
CallToolHandler = Callable[
    [str, dict[str, Any]], Awaitable[Sequence[types.TextContent]]
]


def new_server(name: str) -> Server:
    """Return a ``Server`` built with whichever constructor this SDK needs."""
    if SDK_GENERATION == 1:
        return Server(name)
    return Server(name)


def register_prompts(
    server: Server,
    list_prompts: ListPromptsHandler,
    get_prompt: GetPromptHandler,
) -> None:
    """Register the prompt handlers on ``server``."""
    if SDK_GENERATION == 1:
        server.list_prompts()(list_prompts)  # type: ignore[attr-defined]
        server.get_prompt()(get_prompt)  # type: ignore[attr-defined]
        return

    async def handle_list_prompts(
        _ctx: Any, _params: Any = None
    ) -> types.ListPromptsResult:
        return types.ListPromptsResult(prompts=list(await list_prompts()))

    async def handle_get_prompt(
        _ctx: Any, params: types.GetPromptRequestParams
    ) -> types.GetPromptResult:
        arguments = (
            dict(params.arguments) if params.arguments is not None else None
        )
        return await get_prompt(params.name, arguments)

    server.add_request_handler(
        "prompts/list", types.PaginatedRequestParams, handle_list_prompts
    )
    server.add_request_handler(
        "prompts/get", types.GetPromptRequestParams, handle_get_prompt
    )


def register_tools(
    server: Server,
    list_tools: ListToolsHandler,
    call_tool: CallToolHandler,
) -> None:
    """Register the tool handlers on ``server``."""
    if SDK_GENERATION == 1:
        server.list_tools()(list_tools)  # type: ignore[attr-defined]
        server.call_tool()(call_tool)  # type: ignore[attr-defined]
        return

    async def handle_list_tools(
        _ctx: Any, _params: Any = None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=list(await list_tools()))

    async def handle_call_tool(
        _ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        content = await call_tool(params.name, dict(params.arguments or {}))
        return types.CallToolResult(content=list(content))

    server.add_request_handler(
        "tools/list", types.PaginatedRequestParams, handle_list_tools
    )
    server.add_request_handler(
        "tools/call", types.CallToolRequestParams, handle_call_tool
    )


def decode_message(payload: Any) -> Any:
    """Decode one JSON-RPC envelope from the wire.

    Uses the adapter on 2.x, where ``JSONRPCMessage`` is a union alias that no
    longer carries ``model_validate``, and the root model on 1.x.
    """
    adapter = getattr(types, "jsonrpc_message_adapter", None)
    if adapter is not None:
        return adapter.validate_python(payload)
    return types.JSONRPCMessage.model_validate(payload)  # type: ignore[union-attr]


def encode_message(message: Any) -> str:
    """Encode one JSON-RPC envelope for the wire."""
    return message.model_dump_json(by_alias=True, exclude_none=True)
