import logging
import anyio
import asyncio
import inspect
import aiohttp
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp.shared.message import SessionMessage

from homeassistant.components import conversation
from homeassistant.const import CONF_LLM_HASS_API
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import llm

from .const import CONF_GATEWAY_URL, DEFAULT_GATEWAY_URL, DOMAIN
from .sdk_compat import decode_message, encode_message
from .server import create_server
from .session import Session
from .types import WsMCPServerConfigEntry

_LOGGER = logging.getLogger(__name__)

CONNECT_TASK_KEY = "connect_task"


async def async_setup_entry(hass: HomeAssistant,  entry: WsMCPServerConfigEntry) -> bool:
    """Set up MCP Server from a config entry.

    The reconnect loop is a *config entry background task*, not a plain
    ``hass.async_create_task``. That distinction matters:

    - A plain task lands in ``hass._tasks``, which Home Assistant waits on. The
      loop never returns, so every restart logged
      "Task ... was still running after final writes shutdown stage;
      Integrations should cancel non-critical tasks when receiving the stop
      event to prevent delaying shutdown".
    - A reload did not cancel the previous loop either, so each reload left the
      old loop running next to the new one. A log from a support session showed
      three live ``_connect_loop`` tasks at once, i.e. three concurrent
      websockets to the Xiaozhi cloud answering ``tools/list``.

    A config entry background task is cancelled automatically when the entry is
    unloaded and when Home Assistant stops, which fixes both. The task is also
    kept on the entry so teardown can await its cancellation deterministically.
    """
    task = _create_background_task(
        hass,
        entry,
        _connect_loop(hass, entry),
        name=f"{DOMAIN} connect loop",
    )
    _entry_runtime(hass, entry)[CONNECT_TASK_KEY] = task
    entry.async_on_unload(lambda: _cancel_connect_task(task))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: WsMCPServerConfigEntry) -> bool:
    """Stop the reconnect loop and its session before the entry unloads."""
    await _stop_connect_loop(hass, entry)
    return True


def _create_background_task(
    hass: HomeAssistant,
    entry: WsMCPServerConfigEntry,
    coro,
    name: str,
):
    """Create a task tied to the config entry lifecycle."""
    creator = getattr(entry, "async_create_background_task", None)
    if creator is not None:
        return creator(hass, coro, name)
    # Older Home Assistant: still create a background task so it does not block
    # the awaited task set at shutdown.
    return hass.async_create_background_task(coro, name)


def _entry_runtime(hass: HomeAssistant, entry: WsMCPServerConfigEntry) -> dict:
    """Return the mutable per-entry bookkeeping dict."""
    return hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})


def _cancel_connect_task(task) -> None:
    """Cancel the connect task if it is still running."""
    if task is not None and not task.done():
        task.cancel()


async def _stop_connect_loop(hass: HomeAssistant, entry: WsMCPServerConfigEntry) -> None:
    """Cancel the connect task and wait for it to finish."""
    task = hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get(CONNECT_TASK_KEY)
    if task is None or task.done():
        return
    task.cancel()
    # `asyncio.wait` never raises the task's own cancellation and returns after
    # the timeout, so a socket read that ignores cancellation cannot stall the
    # unload.
    await asyncio.wait({task}, timeout=10)

def async_get_config_entry(hass: HomeAssistant) -> WsMCPServerConfigEntry:
    """Get the first enabled MCP server config entry."""
    config_entries: list[WsMCPServerConfigEntry] = (
        hass.config_entries.async_loaded_entries(DOMAIN)
    )
    if not config_entries:
        raise RuntimeError("Model Context Protocol server is not configured")
    if len(config_entries) > 1:
        raise RuntimeError("Found multiple Model Context Protocol configurations")
    return config_entries[0]


def _set_status(
    hass: HomeAssistant,
    entry: WsMCPServerConfigEntry,
    status: str,
) -> None:
    """Publish the connection status entity for this entry."""
    hass.states.async_set(f"{DOMAIN}.{entry.entry_id}_status", status)


async def _context_with_admin_user(hass: HomeAssistant) -> Context:
    """Return a Context carrying an admin user id, for authorized LLM API access.

    A cloud-initiated MCP session has no inbound user, but Home Assistant 2026.11
    only hands out an LLM API instance to an admin user. Home Assistant's own
    ``mcp_server`` integration gets the user from the HTTP request; this
    integration has no request to read, so it uses the first active admin.

    The Context is still a real ``Context`` even when no admin exists: the
    authorization check then rejects the call the same way Home Assistant would
    for an unauthorized user, rather than crashing on a missing attribute.
    """
    return Context(user_id=await _first_admin_user_id(hass))


async def _first_admin_user_id(hass: HomeAssistant) -> str | None:
    """Return the first active admin user id, or None when there is none."""
    auth = getattr(hass, "auth", None)
    if auth is None:
        return None
    users = auth.async_get_users()
    # AuthManager.async_get_users is a coroutine on current Home Assistant; guard
    # against a synchronous implementation so this works either way.
    if inspect.isawaitable(users):
        users = await users
    for user in users:
        if getattr(user, "is_admin", False) and getattr(user, "is_active", True):
            return user.id
    return None


async def _connect_loop(hass: HomeAssistant, entry: WsMCPServerConfigEntry) -> None:
    """Reconnect on failure loop.

    Returns cleanly on cancellation so unloading the entry or stopping Home
    Assistant leaves no task behind.
    """
    try:
        while True:
            try:
                _LOGGER.info("mcp websocket.py loop")
                if await _connect_to_client(hass, entry) == False:
                    break
            except asyncio.CancelledError:
                raise
            except Exception as e:
                _LOGGER.warning("mcp WebSocket disconnected or failed: %s", e)
            _LOGGER.info("mcp websocket.py retry after 20 seconds")
            await asyncio.sleep(20)  # 20秒后重连
    except asyncio.CancelledError:
        _LOGGER.info("mcp connect loop cancelled")
        raise
    finally:
        _set_status(hass, entry, "disconnected")

async def _connect_to_client(hass: HomeAssistant, entry: WsMCPServerConfigEntry) -> None:
    """Connect to external WebSocket endpoint as MCP server."""
    #entry = async_get_config_entry(hass)
    session_manager = entry.runtime_data
    endpoint = entry.data.get("client_endpoint")
    if not endpoint:
        _LOGGER.error("No client endpoint configured in config entry")
        return False

    _LOGGER.info("mcp websocket.py _connect_to_client")
    context = llm.LLMContext(
        platform=DOMAIN,
        # Home Assistant 2026.11 made llm.async_get_api authorize the caller:
        # ``async_get_authorized_api_instance`` reads ``llm_context.context.user_id``
        # and requires an admin user when the API sets ``requires_admin``. Passing a
        # bare dict here made that read raise
        # ``AttributeError: 'dict' object has no attribute 'user_id'``, which failed
        # ``tools/list``; the Xiaozhi cloud answers a failed ``tools/list`` by closing
        # the socket with code 4004, so the endpoint stayed "未连接".
        # A real Context carrying an admin user id satisfies the check. There is no
        # inbound user for a cloud-initiated session, so the first admin is used.
        context=await _context_with_admin_user(hass),
        language="*",
        assistant=conversation.DOMAIN,
        device_id=None,
    )
    llm_api_id = entry.data[CONF_LLM_HASS_API]
    gateway_url = entry.data.get(CONF_GATEWAY_URL, DEFAULT_GATEWAY_URL)
    _LOGGER.info("mcp llm_api_id: %s", llm_api_id)
    server = await create_server(hass, llm_api_id, context, gateway_url, entry.data)
    options = await hass.async_add_executor_job(server.create_initialization_options)

    read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
    write_stream, write_stream_reader = anyio.create_memory_object_stream(0)
    
    bReConnect = True
    async with session_manager.create(Session(read_stream_writer)) as session_id:
        _LOGGER.info("mcp Connecting to MCP client at: %s", endpoint)
        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(timeout=timeout) as client_session:
            try:
                async with client_session.ws_connect(endpoint) as ws:
                    async def ws_reader():
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                try:
                                    json_data = msg.json()
                                    message = decode_message(json_data)
                                    #_LOGGER.info("mcp reader: %s", message)
                                    #await read_stream_writer.send(message)
                                    session_message = SessionMessage(message)
                                    _LOGGER.info("mcp reader: %s", session_message)
                                    await read_stream_writer.send(session_message)
                                except Exception as err:
                                    _LOGGER.error("mcp Invalid message from client: %s", err)
                            elif msg.type == aiohttp.WSMsgType.CLOSE:
                                _LOGGER.error("mcp WebSocket closed: %s", msg.extra)
                            elif msg.type == aiohttp.WSMsgType.ERROR:
                                _LOGGER.error("mcp WebSocket error: %s", msg.data)
                        _LOGGER.info("websocket was closed")
                        tg.cancel_scope.cancel()  #立即取消任务组,避免50秒的心跳等待
                    async def ws_writer():
                        #async for message in write_stream_reader:
                        #    _LOGGER.info("mcp writer: %s", message)
                        #    await ws.send_str(message.model_dump_json(by_alias=True, exclude_none=True))
                        async for session_message in write_stream_reader:
                            _LOGGER.info("mcp writer: %s", session_message)
                            # 从 SessionMessage 中提取实际的 JSONRPCMessage
                            actual_message = session_message.message
                            await ws.send_str(encode_message(actual_message))
                        _LOGGER.info("disconnect websocket")
                        nonlocal bReConnect
                        bReConnect = False
                        await ws.close()  #断开旧websocket连接
                    async def heartbeat():
                        while True:
                            try:
                                await asyncio.sleep(50)
                                _LOGGER.info("mcp heartbeat")
                                await ws.ping()
                            except Exception as e:
                                _LOGGER.info("mcp heartbeat ping failed: %s", e)
                                break  # 主动退出 heartbeat，让整个连接关闭并重连
                    async with anyio.create_task_group() as tg:
                        tg.start_soon(ws_reader)
                        tg.start_soon(ws_writer)
                        tg.start_soon(heartbeat)
                        await server.run(read_stream, write_stream, options)
            except Exception as e:
                _LOGGER.exception("mcp Failed to connect to client WebSocket at %s: %s", endpoint, e)
    return bReConnect
