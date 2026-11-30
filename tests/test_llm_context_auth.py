"""Regression tests for the authorized LLM API context.

Home Assistant 2026.11 began authorizing ``llm.async_get_api``:
``async_get_authorized_api_instance`` reads ``llm_context.context.user_id`` and
requires an admin user whenever the API declares ``requires_admin``.

This integration used to pass a bare ``{}`` dict as that context, so the read
raised ``AttributeError: 'dict' object has no attribute 'user_id'`` inside the
``tools/list`` handler. The Xiaozhi cloud answers a failed ``tools/list`` by
closing the socket with code 4004, which is what surfaced as the endpoint
staying "未连接".

``websocket_transport._context_with_admin_user`` must therefore always return a
real ``Context`` with an admin user id when one exists.
"""

import importlib
import sys
import types as pytypes
from pathlib import Path

import pytest


COMPONENT_PATH = Path(__file__).parents[1] / "custom_components" / "ws_mcp_server"


class _Context:
    """Stands in for homeassistant.core.Context."""

    def __init__(self, user_id=None, parent_id=None, id=None):
        self.user_id = user_id
        self.parent_id = parent_id
        self.id = id or "ctx-1"


class _User:
    def __init__(self, user_id, is_admin=True, is_active=True):
        self.id = user_id
        self.is_admin = is_admin
        self.is_active = is_active


class _Auth:
    def __init__(self, users, is_async=True):
        self._users = users
        self._is_async = is_async

    def async_get_users(self):
        # Current Home Assistant exposes this as a coroutine function.
        if self._is_async:
            async def _gen():
                return list(self._users)

            return _gen()
        return list(self._users)


class _Hass:
    def __init__(self, users=(), is_async=True):
        self.auth = _Auth(users, is_async=is_async)


@pytest.fixture
def transport(monkeypatch):
    """Import websocket_transport with Home Assistant stubbed out."""

    def module(name, **attrs):
        mod = pytypes.ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        monkeypatch.setitem(sys.modules, name, mod)
        return mod

    module("homeassistant", core=pytypes.ModuleType("homeassistant.core"))
    module(
        "homeassistant.core",
        HomeAssistant=_Hass,
        Context=_Context,
        callback=lambda func: func,
    )
    module(
        "homeassistant.const",
        CONF_LLM_HASS_API="llm_hass_api",
        ATTR_ENTITY_ID="entity_id",
    )
    module(
        "homeassistant.exceptions",
        HomeAssistantError=type("HomeAssistantError", (Exception,), {}),
    )
    llm_module = module(
        "homeassistant.helpers.llm",
        Tool=type("Tool", (), {}),
        ToolInput=type("ToolInput", (), {}),
        ToolResult=type("ToolResult", (), {}),
        LLMContext=type("LLMContext", (), {}),
        APIInstance=type("APIInstance", (), {}),
        LLM_API_ASSIST="assist",
        async_get_api=None,
        async_get_apis=None,
    )
    module(
        "homeassistant.helpers",
        llm=llm_module,
        area_registry=module("homeassistant.helpers.area_registry", async_get=None),
        device_registry=module("homeassistant.helpers.device_registry", async_get=None),
        entity_registry=module("homeassistant.helpers.entity_registry", async_get=None),
    )
    module("homeassistant.components.climate", DOMAIN="climate")
    conversation = module("homeassistant.components.conversation", DOMAIN="conversation")
    module("homeassistant.components", conversation=conversation)
    module("homeassistant.util", ulid=module("homeassistant.util.ulid", ulid_now=lambda: "01ULID"))
    module(
        "homeassistant.config_entries",
        ConfigEntry=type("ConfigEntry", (), {}),
    )

    package = pytypes.ModuleType("ws_mcp_server")
    package.__path__ = [str(COMPONENT_PATH)]
    monkeypatch.setitem(sys.modules, "ws_mcp_server", package)
    for name in (
        "websocket_transport",
        "server",
        "sdk_compat",
        "schema_compat",
        "tool_names",
        "tool_schema",
        "session",
        "types",
        "const",
        "gateway_context",
    ):
        monkeypatch.delitem(sys.modules, f"ws_mcp_server.{name}", raising=False)
    monkeypatch.delitem(sys.modules, "sdk_compat", raising=False)

    return importlib.import_module("ws_mcp_server.websocket_transport")


@pytest.mark.asyncio
async def test_returns_a_context_object_with_admin_user_id(transport):
    """The admin's user id lands on a real Context, not a dict."""
    hass = _Hass([_User("admin-1")])

    ctx = await transport._context_with_admin_user(hass)

    assert isinstance(ctx, _Context)
    assert ctx.user_id == "admin-1"


@pytest.mark.asyncio
async def test_skips_non_admin_users(transport):
    """Only an admin user authorizes the API."""
    hass = _Hass([_User("normal-1", is_admin=False), _User("admin-2")])

    ctx = await transport._context_with_admin_user(hass)

    assert ctx.user_id == "admin-2"


@pytest.mark.asyncio
async def test_skips_inactive_admins(transport):
    """An inactive admin cannot authorize either."""
    hass = _Hass([_User("gone-admin", is_admin=True, is_active=False), _User("admin-3")])

    ctx = await transport._context_with_admin_user(hass)

    assert ctx.user_id == "admin-3"


@pytest.mark.asyncio
async def test_context_is_real_even_without_any_admin(transport):
    """With no admin the object still has .user_id, so no AttributeError."""
    hass = _Hass([_User("normal", is_admin=False)])

    ctx = await transport._context_with_admin_user(hass)

    assert isinstance(ctx, _Context)
    assert ctx.user_id is None
    # The important part: the authorization check can read the attribute.
    assert getattr(ctx, "user_id", "missing") is None


@pytest.mark.asyncio
async def test_context_survives_missing_auth(transport):
    """A hass without an auth manager degrades to a Context, never a crash."""

    class _NoAuth:
        pass

    ctx = await transport._context_with_admin_user(_NoAuth())

    assert isinstance(ctx, _Context)
    assert ctx.user_id is None


@pytest.mark.asyncio
async def test_transport_does_not_pass_a_dict_context(transport):
    """The regression itself: a bare dict broke .user_id."""
    source = (COMPONENT_PATH / "websocket_transport.py").read_text(encoding="utf-8")

    assert "context={}" not in source
    assert "_context_with_admin_user(hass)" in source


