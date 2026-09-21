"""Resolve configured tool names against the tools a Home Assistant LLM API exposes."""

from __future__ import annotations

from collections.abc import Iterable

TOOL_NAME_NAMESPACE_SEPARATOR = "__"


def resolve_tool_name(
    exposed_tool_names: Iterable[str],
    configured_tool_name: str | None,
) -> str | None:
    """Return the exposed tool name matching the configured tool name.

    Home Assistant namespaces every LLM tool with the domain of the integration
    that offers it, and that prefix is written by the offering integration:

    - Home Assistant 2026.7 and later name a script tool
      ``script__<script_id>`` (``ScriptTool`` in ``components/script/llm.py``).
    - Home Assistant 2026.9 moved the generic intents into the ``intent``
      integration, which names them ``intent__HassTurnOn``.

    A configured tool name is therefore matched on its exact name first, and
    then on the un-namespaced suffix, so a bare ``set_multiple_ac_hvac_mode``
    keeps working after Home Assistant starts prefixing it with ``script__``.
    An ambiguous suffix match is rejected rather than guessed.
    """
    if not configured_tool_name:
        return None

    exposed_names = _unique_names(exposed_tool_names)
    if configured_tool_name in exposed_names:
        return configured_tool_name

    suffix = f"{TOOL_NAME_NAMESPACE_SEPARATOR}{configured_tool_name}"
    suffix_matches = [name for name in exposed_names if name.endswith(suffix)]
    if suffix_matches:
        return suffix_matches[0] if len(suffix_matches) == 1 else None

    # The configured name may already carry a namespace while the running Home
    # Assistant exposes the bare name.
    if TOOL_NAME_NAMESPACE_SEPARATOR in configured_tool_name:
        unnamespaced_name = configured_tool_name.rsplit(
            TOOL_NAME_NAMESPACE_SEPARATOR,
            1,
        )[-1]
        if unnamespaced_name in exposed_names:
            return unnamespaced_name

    return None


def _unique_names(exposed_tool_names: Iterable[str]) -> list[str]:
    names: list[str] = []
    for name in exposed_tool_names:
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    return names
