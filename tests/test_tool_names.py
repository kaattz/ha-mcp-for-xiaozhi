import importlib.util
import sys
from pathlib import Path

import pytest


MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "ws_mcp_server"
    / "tool_names.py"
)
spec = importlib.util.spec_from_file_location("tool_names", MODULE_PATH)
tool_names = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules["tool_names"] = tool_names
spec.loader.exec_module(tool_names)

resolve_tool_name = tool_names.resolve_tool_name


def test_resolve_tool_name_prefers_exact_match():
    assert (
        resolve_tool_name(
            ["intent__HassTurnOn", "HassTurnOn"],
            "HassTurnOn",
        )
        == "HassTurnOn"
    )


def test_resolve_tool_name_matches_integration_namespaced_tool():
    """Home Assistant 2026.9 names script tools 'script__<script_id>'."""
    assert (
        resolve_tool_name(
            [
                "intent__HassTurnOn",
                "script__set_multiple_ac_hvac_mode",
                "script__set_multiple_ac_temperature",
            ],
            "set_multiple_ac_hvac_mode",
        )
        == "script__set_multiple_ac_hvac_mode"
    )


def test_resolve_tool_name_accepts_already_namespaced_configuration():
    assert resolve_tool_name(
        ["script__set_multiple_ac_hvac_mode"],
        "script__set_multiple_ac_hvac_mode",
    ) == "script__set_multiple_ac_hvac_mode"


def test_resolve_tool_name_accepts_namespaced_configuration_before_namespacing():
    assert (
        resolve_tool_name(
            ["set_multiple_ac_hvac_mode"],
            "script__set_multiple_ac_hvac_mode",
        )
        == "set_multiple_ac_hvac_mode"
    )


def test_resolve_tool_name_returns_none_when_tool_is_not_exposed():
    assert (
        resolve_tool_name(
            ["intent__HassTurnOn", "script__another_script"],
            "set_multiple_ac_hvac_mode",
        )
        is None
    )


def test_resolve_tool_name_returns_none_for_ambiguous_suffix_match():
    assert (
        resolve_tool_name(
            ["script__set_multiple_ac_hvac_mode", "pyscript__set_multiple_ac_hvac_mode"],
            "set_multiple_ac_hvac_mode",
        )
        is None
    )


def test_resolve_tool_name_deduplicates_exposed_names():
    assert (
        resolve_tool_name(
            ["script__set_multiple_ac_hvac_mode", "script__set_multiple_ac_hvac_mode"],
            "set_multiple_ac_hvac_mode",
        )
        == "script__set_multiple_ac_hvac_mode"
    )


@pytest.mark.parametrize("exposed_tool_names", [[], (), iter([])])
def test_resolve_tool_name_returns_none_without_exposed_tools(exposed_tool_names):
    assert resolve_tool_name(exposed_tool_names, "set_multiple_ac_hvac_mode") is None
