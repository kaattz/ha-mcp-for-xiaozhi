"""Regression tests for the connect-loop task lifecycle.

The reconnect loop used to be started with a plain ``hass.async_create_task``,
which put it in ``hass._tasks`` -- the set Home Assistant waits on during its
final write stage. Because the loop never returns, every restart logged:

    Task ... coro=<_connect_loop() ...> was still running after final writes
    shutdown stage; Integrations should cancel non-critical tasks when
    receiving the stop event to prevent delaying shutdown

Reloading the entry leaked the old loop too: a support log showed three live
``_connect_loop`` tasks at once, i.e. three concurrent websockets to the
Xiaozhi cloud answering ``tools/list``.

The loop must therefore be created as a *config entry background task* (which
Home Assistant cancels on unload and on shutdown) and cancelled explicitly on
unload.
"""

import asyncio
import contextlib
import importlib
import sys
import types as pytypes
from pathlib import Path

import pytest


COMPONENT_PATH = Path(__file__).parents[1] / "custom_components" / "ws_mcp_server"


class _Context:
    def __init__(self, user_id=None):
        self.user_id = user_id


class _Entry:
    """Stands in for a HomeAssistant ConfigEntry."""

    def __init__(self, entry_id="entry-1", supports_background_task=True):
        self.entry_id = entry_id
        self.runtime_data = None
        self.on_unload = []
        self._supports_background_task = supports_background_task

    def async_on_unload(self, func):
        self.on_unload.append(func)

    def async_create_background_task(self, hass, coro, name):
        if not self._supports_background_task:
            raise AssertionError("not supported")
        return hass.async_create_background_task(coro, name)

    def run_on_unload(self):
        for func in self.on_unload:
            func()
        self.on_unload.clear()


class _States:
    def __init__(self):
        self.values = {}

    def async_set(self, entity_id, state):
        self.values[entity_id] = state


class _Hass:
    def __init__(self):
        self.data = {}
        self.states = _States()
        self.tasks = []

    def async_create_background_task(self, coro, name):
        task = asyncio.get_running_loop().create_task(coro, name=name)
        self.tasks.append(task)
        return task

    def async_create_task(self, coro, name=None):
        task = asyncio.get_running_loop().create_task(coro, name=name)
        self.tasks.append(task)
        return task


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
    module("homeassistant.util", ulid=module("homeassistant.util.ulid", ulid_now=lambda: "01U"))
    module("homeassistant.config_entries", ConfigEntry=type("ConfigEntry", (), {}))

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
async def test_connect_loop_is_a_background_task(transport, monkeypatch):
    """The loop must be a background task, not a plain awaited task."""
    hass = _Hass()
    entry = _Entry()
    created = {}

    def fake_loop(hass_, entry_):
        created["called"] = True

        async def _never():
            await asyncio.sleep(3600)

        return _never()

    monkeypatch.setattr(transport, "_connect_loop", fake_loop)

    await transport.async_setup_entry(hass, entry)

    task = hass.data[transport.DOMAIN][entry.entry_id][transport.CONNECT_TASK_KEY]
    assert created["called"] is True
    assert task in hass.tasks
    assert not task.done()
    task.cancel()


@pytest.mark.asyncio
async def test_unload_cancels_the_connect_task(transport, monkeypatch):
    """Unloading must cancel the loop instead of leaking it."""
    hass = _Hass()
    entry = _Entry()
    started = asyncio.Event()

    def fake_loop(hass_, entry_):
        async def _never():
            started.set()
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                raise

        return _never()

    monkeypatch.setattr(transport, "_connect_loop", fake_loop)
    await transport.async_setup_entry(hass, entry)
    await started.wait()

    task = hass.data[transport.DOMAIN][entry.entry_id][transport.CONNECT_TASK_KEY]
    await transport.async_unload_entry(hass, entry)

    assert task.cancelled() or task.done()


@pytest.mark.asyncio
async def test_unload_is_safe_without_a_task(transport):
    """Unload before setup (or after shutdown) must be a no-op."""
    hass = _Hass()
    entry = _Entry()

    await transport.async_unload_entry(hass, entry)  # must not raise


@pytest.mark.asyncio
async def test_unload_is_idempotent(transport, monkeypatch):
    """A second unload after cancellation must not raise."""
    hass = _Hass()
    entry = _Entry()

    def fake_loop(hass_, entry_):
        async def _never():
            await asyncio.sleep(3600)

        return _never()

    monkeypatch.setattr(transport, "_connect_loop", fake_loop)
    await transport.async_setup_entry(hass, entry)

    await transport.async_unload_entry(hass, entry)
    await transport.async_unload_entry(hass, entry)  # must not raise


@pytest.mark.asyncio
async def test_on_unload_registered_for_task(transport, monkeypatch):
    """entry.async_on_unload must also cancel the loop."""
    hass = _Hass()
    entry = _Entry()

    def fake_loop(hass_, entry_):
        async def _never():
            await asyncio.sleep(3600)

        return _never()

    monkeypatch.setattr(transport, "_connect_loop", fake_loop)
    await transport.async_setup_entry(hass, entry)

    task = hass.data[transport.DOMAIN][entry.entry_id][transport.CONNECT_TASK_KEY]
    entry.run_on_unload()

    # Cancellation is delivered on the next loop iteration.
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled() or task.done()


@pytest.mark.asyncio
async def test_connect_loop_sets_disconnected_status_on_cancel(transport):
    """Cancellation updates the status entity instead of leaving it stale."""
    hass = _Hass()
    entry = _Entry()

    task = asyncio.get_running_loop().create_task(transport._connect_loop(hass, entry))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert hass.states.values[f"{transport.DOMAIN}.{entry.entry_id}_status"] == (
        "disconnected"
    )


@pytest.mark.asyncio
async def test_connect_loop_propagates_cancellation(transport, monkeypatch):
    """A cancellation during connect must not be swallowed as an error."""
    hass = _Hass()
    entry = _Entry()
    hits = []

    async def cancelling_connect(hass_, entry_):
        hits.append(1)
        raise asyncio.CancelledError

    monkeypatch.setattr(transport, "_connect_to_client", cancelling_connect)

    with pytest.raises(asyncio.CancelledError):
        await transport._connect_loop(hass, entry)
    # It must not have retried after the cancellation.
    assert len(hits) == 1
