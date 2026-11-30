"""Regression tests for the Home Assistant tool-result envelope change.

Home Assistant 2026.10 changed ``llm.APIInstance.async_call_tool`` to return an
``llm.ToolResult`` dataclass (``{"data": ..., "error": bool}``) instead of the
raw ``JsonObjectType`` dict it returned through 2026.9. Serializing that
dataclass with ``json.dumps`` raises
``TypeError: Object of type ToolResult is not JSON serializable``, which broke
every tool call once the integration ran on a newer Home Assistant.

``server._tool_response_payload`` unwraps ``data`` so both generations work.
It is imported here through a stub of the Home Assistant modules ``server``
imports, keeping the test focused on the envelope handling.
"""

import importlib
import sys
import types as pytypes
from pathlib import Path

import pytest


COMPONENT_PATH = Path(__file__).parents[1] / "custom_components" / "ws_mcp_server"


class _ToolResult:
    """Stands in for homeassistant.helpers.llm.ToolResult (2026.10+)."""

    def __init__(self, data, error=False):
        self.data = data
        self.error = error


@pytest.fixture
def server_module(monkeypatch):
    """Import ws_mcp_server.server with Home Assistant stubbed out."""

    def module(name, **attrs):
        mod = pytypes.ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        monkeypatch.setitem(sys.modules, name, mod)
        return mod

    class _Hass:
        states = None

    module("homeassistant", core=pytypes.ModuleType("homeassistant.core"))
    module("homeassistant.core", HomeAssistant=_Hass)
    module(
        "homeassistant.exceptions",
        HomeAssistantError=type("HomeAssistantError", (Exception,), {}),
    )
    module(
        "homeassistant.const",
        ATTR_ENTITY_ID="entity_id",
        CONF_LLM_HASS_API="llm_hass_api",
    )
    llm_module = module(
        "homeassistant.helpers.llm",
        Tool=type("Tool", (), {}),
        ToolInput=type("ToolInput", (), {}),
        ToolResult=_ToolResult,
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

    package = pytypes.ModuleType("ws_mcp_server")
    package.__path__ = [str(COMPONENT_PATH)]
    monkeypatch.setitem(sys.modules, "ws_mcp_server", package)
    for name in ("server", "sdk_compat", "schema_compat", "tool_names", "tool_schema"):
        monkeypatch.delitem(sys.modules, f"ws_mcp_server.{name}", raising=False)
    monkeypatch.delitem(sys.modules, "sdk_compat", raising=False)

    return importlib.import_module("ws_mcp_server.server")


def test_unwraps_tool_result_dataclass(server_module):
    """HA 2026.10+: the dataclass is reduced to its data payload."""
    result = server_module._tool_response_payload(
        _ToolResult({"success": True, "response_type": "action_done"})
    )

    assert result == {"success": True, "response_type": "action_done"}


def test_unwraps_tool_result_with_error_flag(server_module):
    """The error flag does not hide the payload."""
    result = server_module._tool_response_payload(_ToolResult({"result": "x"}, error=True))

    assert result == {"result": "x"}


def test_passes_plain_dict_through(server_module):
    """HA 2026.9 and earlier returned a bare dict; it must be unchanged."""
    payload = {"success": True, "data": {"success": [{"id": "light.kitchen"}]}}

    assert server_module._tool_response_payload(payload) == payload


def test_does_not_unwrap_a_dict_that_has_a_data_key(server_module):
    """A dict payload keeps its own ``data`` member."""
    payload = {"data": 1, "other": 2}

    assert server_module._tool_response_payload(payload) == payload


def test_payload_is_json_serializable(server_module):
    """The whole point: the unwrapped payload survives json.dumps."""
    import json

    serialized = json.dumps(server_module._tool_response_payload(_ToolResult({"a": 1})))

    assert serialized == '{"a": 1}'


def test_server_wraps_both_call_sites(server_module):
    """Both call_tool return paths use the envelope helper."""
    source = (COMPONENT_PATH / "server.py").read_text(encoding="utf-8")

    assert source.count("_tool_response_payload(tool_response)") == 2
    assert "json.dumps(tool_response)" not in source
    assert "_json_response(tool_response)" not in source
