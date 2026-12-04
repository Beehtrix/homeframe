"""HA WebSocket client — FR-HA-1, FR-HA-2, and the M0 "one shared HA WS" gate."""

from __future__ import annotations

import asyncio
from collections import Counter

import pytest

from homeframe.ha.client import ConnectionState, HAClient, check_connection
from homeframe.ha.errors import HACommandError, HANotConnected
from homeframe.ha.states import StateStore
from homeframe.ha.templates import TemplateStore
from tests.doubles.mock_ha import VALID_TOKEN, MockHA
from tests.doubles.recording_log import RecordingLog


@pytest.fixture
async def ha() -> MockHA:
    async with MockHA() as server:
        yield server


async def connected_client(server: MockHA, **kwargs) -> HAClient:
    client = HAClient(initial_backoff=0.01, max_backoff=0.05, **kwargs)
    client.configure(server.http_url, VALID_TOKEN)
    await client.start()
    assert await client.wait_connected(timeout=5)
    return client


async def wait_for_state(client: HAClient, state: ConnectionState, timeout: float = 5.0) -> None:
    """Poll until the client reaches ``state``; a fixed sleep fails on a loaded host."""
    async with asyncio.timeout(timeout):
        while client.state is not state:
            await asyncio.sleep(0.01)


# --- connect / auth (FR-HA-1) ---------------------------------------------


async def test_connects_and_authenticates(ha: MockHA) -> None:
    client = await connected_client(ha)
    try:
        assert client.is_connected
        assert client.state is ConnectionState.CONNECTED
        assert client.info().ha_version == "2025.7.0"
    finally:
        await client.stop()


async def test_invalid_token_is_terminal_not_retried(ha: MockHA) -> None:
    """FR-HA-1: invalid token → clear error, no crash. And no retry storm."""
    client = HAClient(initial_backoff=0.01, max_backoff=0.02)
    client.configure(ha.http_url, "wrong-token")
    await client.start()

    assert not await client.wait_connected(timeout=1)
    await asyncio.sleep(0.2)
    try:
        assert client.state is ConnectionState.AUTH_FAILED
        assert "Invalid access token" in (client.info().last_error or "")
        # Terminal means terminal: it must not keep hammering HA.
        attempts = ha.auth_attempts
        await asyncio.sleep(0.2)
        assert ha.auth_attempts == attempts
    finally:
        await client.stop()


async def test_reconfigure_clears_auth_failure(ha: MockHA) -> None:
    """Fixing the token in the wizard must un-stick a terminal auth failure."""
    client = HAClient(initial_backoff=0.01, max_backoff=0.02)
    client.configure(ha.http_url, "wrong-token")
    await client.start()
    try:
        await wait_for_state(client, ConnectionState.AUTH_FAILED)

        client.configure(ha.http_url, VALID_TOKEN)
        await client.restart()
        assert await client.wait_connected(timeout=5)
    finally:
        await client.stop()


async def test_unreachable_host_reports_error_without_crashing() -> None:
    client = HAClient(initial_backoff=0.01, max_backoff=0.02)
    client.configure("http://127.0.0.1:1", VALID_TOKEN)  # nothing listening
    await client.start()
    try:
        assert not await client.wait_connected(timeout=0.5)
        assert client.state is not ConnectionState.CONNECTED
        assert client.info().reconnect_attempts >= 1
    finally:
        await client.stop()


# --- commands --------------------------------------------------------------


async def test_send_command_returns_result(ha: MockHA) -> None:
    client = await connected_client(ha)
    try:
        states = await client.send_command("get_states")
        assert any(s["entity_id"] == "light.kitchen_main" for s in states)
    finally:
        await client.stop()


async def test_concurrent_commands_are_not_crossed(ha: MockHA) -> None:
    """Each command must resolve with *its own* result, not another's."""
    client = await connected_client(ha)
    try:
        results = await asyncio.gather(
            client.send_command("get_states"),
            client.send_command("config/area_registry/list"),
            client.send_command("config/device_registry/list"),
            client.send_command("get_config"),
        )
        states, areas, devices, config = results
        assert isinstance(states, list) and states[0]["entity_id"]
        assert {a["area_id"] for a in areas} == {"kitchen", "bedroom", "garage"}
        assert devices[0]["id"].startswith("dev_")
        assert config["version"] == "2025.7.0"
    finally:
        await client.stop()


async def test_command_error_surfaces(ha: MockHA) -> None:
    client = await connected_client(ha)
    try:
        with pytest.raises(HACommandError) as exc:
            await client.send_command("no_such_command")
        assert exc.value.code == "unknown_command"
    finally:
        await client.stop()


async def test_command_while_disconnected_raises(ha: MockHA) -> None:
    client = HAClient(initial_backoff=0.01)
    client.configure(ha.http_url, VALID_TOKEN)
    with pytest.raises(HANotConnected):
        await client.send_command("get_states")


async def test_call_service_reaches_ha(ha: MockHA) -> None:
    client = await connected_client(ha)
    try:
        await client.send_command(
            "call_service",
            domain="light",
            service="turn_on",
            target={"entity_id": "light.kitchen_main"},
            service_data={"brightness": 128},
        )
        assert len(ha.service_calls) == 1
        call = ha.service_calls[0]
        assert (call.domain, call.service) == ("light", "turn_on")
        assert call.service_data == {"brightness": 128}
    finally:
        await client.stop()


# --- subscriptions ---------------------------------------------------------


async def test_subscription_receives_events(ha: MockHA) -> None:
    client = await connected_client(ha)
    received: list[dict] = []
    try:
        await client.subscribe(received.append, event_type="state_changed")
        await ha.set_state("light.kitchen_main", "off")
        await asyncio.sleep(0.1)

        assert len(received) == 1
        assert received[0]["data"]["entity_id"] == "light.kitchen_main"
        assert received[0]["data"]["new_state"]["state"] == "off"
    finally:
        await client.stop()


async def test_unsubscribe_stops_events(ha: MockHA) -> None:
    client = await connected_client(ha)
    received: list[dict] = []
    try:
        key = await client.subscribe(received.append, event_type="state_changed")
        await client.unsubscribe(key)
        await ha.set_state("light.kitchen_main", "off")
        await asyncio.sleep(0.1)
        assert received == []
    finally:
        await client.stop()


async def test_one_bad_callback_does_not_break_others(ha: MockHA) -> None:
    client = await connected_client(ha)
    good: list[dict] = []
    try:
        await client.subscribe(
            lambda _e: (_ for _ in ()).throw(RuntimeError("boom")),
            event_type="state_changed",
        )
        await client.subscribe(good.append, event_type="state_changed")
        await ha.set_state("light.kitchen_main", "off")
        await asyncio.sleep(0.1)
        assert len(good) == 1
        assert client.is_connected
    finally:
        await client.stop()


# --- reconnect (FR-HA-2) ---------------------------------------------------


async def test_reconnects_after_connection_drop(ha: MockHA) -> None:
    """Kill and restore HA; the backend reconnects without a restart."""
    client = await connected_client(ha)
    try:
        assert client.is_connected
        connections_before = ha.total_connections

        await ha.drop_all_connections()
        await asyncio.sleep(0.05)

        assert await client.wait_connected(timeout=5)
        assert ha.total_connections > connections_before
    finally:
        await client.stop()


async def test_subscriptions_survive_a_reconnect(ha: MockHA) -> None:
    """A caller subscribes once and keeps receiving across an HA restart."""
    client = await connected_client(ha)
    received: list[dict] = []
    try:
        await client.subscribe(received.append, event_type="state_changed")

        await ha.drop_all_connections()
        await asyncio.sleep(0.05)
        assert await client.wait_connected(timeout=5)
        await asyncio.sleep(0.05)

        await ha.set_state("light.kitchen_main", "off")
        await asyncio.sleep(0.1)
        assert len(received) == 1
    finally:
        await client.stop()


async def reconnect(ha: MockHA, client: HAClient) -> None:
    """Sever HA and wait until the client is back *and* its hooks have run."""
    await ha.drop_all_connections()
    await asyncio.sleep(0.05)
    assert await client.wait_connected(timeout=5)
    assert await client.wait_ready(timeout=5)
    await asyncio.sleep(0.05)


async def test_state_and_template_stores_hold_one_subscription_across_reconnects(
    ha: MockHA,
) -> None:
    """The leak: every reconnect used to add a live `subscribe_entities` and a
    live `render_template`, and the fan-out multiplied per HA restart.

    The invariant, not the traffic count, is the assertion: after settling,
    one live subscription per store, and one event per state change. The
    traffic is pinned too, because it says how the invariant is kept — the
    client re-issues the old key, the store subscribes fresh, then drops the
    re-issued one.
    """
    client = HAClient(initial_backoff=0.01, max_backoff=0.05)
    client.configure(ha.http_url, VALID_TOKEN)
    states = StateStore(client)
    templates = TemplateStore(client)
    client.on_connect(states.on_ha_connected)
    client.on_connect(templates.on_ha_connected)
    await client.start()
    assert await client.wait_connected(timeout=5)
    assert await client.wait_ready(timeout=5)

    state_events: list[dict] = []
    template_events: list[tuple] = []
    states.listen(state_events.append)
    templates.listen(lambda key, result, error: template_events.append((key, result, error)))
    try:
        await states.acquire({"light.kitchen_main"})
        await templates.acquire("{{ states('light.kitchen_main') }}")
        await asyncio.sleep(0.05)

        for _ in range(3):
            await reconnect(ha, client)

        assert len(client._subscriptions) == 2  # noqa: SLF001
        assert all(s.active_id is not None for s in client._subscriptions.values())  # noqa: SLF001
        kinds = Counter(command["type"] for command in ha.commands_received)
        # 1 + (re-issue + fresh) per reconnect, and one unsubscribe per store
        # per reconnect for the re-issued key.
        assert kinds["subscribe_entities"] == 7
        assert kinds["render_template"] == 7
        assert kinds["unsubscribe_events"] == 6

        state_events.clear()
        template_events.clear()
        await ha.set_state("light.kitchen_main", "off")
        await asyncio.sleep(0.1)
        assert len(state_events) == 1
        assert len(template_events) == 1
    finally:
        await client.stop()


async def test_a_rejected_subscribe_leaves_no_dead_entry(ha: MockHA) -> None:
    """HA refusing the command means it holds nothing; neither must we, or the
    next reconnect re-issues the same refused command forever."""
    ha.strict_entity_ids = True
    client = await connected_client(ha)
    try:
        before = len(client._subscriptions)  # noqa: SLF001
        with pytest.raises(HACommandError) as exc:
            await client.subscribe(
                lambda _e: None,
                command_type="subscribe_entities",
                entity_ids=["binary_sensor.Kitchen-Presence"],
            )
        assert exc.value.code == "invalid_format"
        assert len(client._subscriptions) == before  # noqa: SLF001
    finally:
        await client.stop()


async def test_a_timed_out_subscribe_is_still_deferred(ha: MockHA, monkeypatch) -> None:
    """A timeout is a different animal: HA may well be holding the
    subscription, and the store has no retry path of its own, so the entry is
    kept and re-issued on the next reconnect."""
    recorder = RecordingLog()
    monkeypatch.setattr("homeframe.ha.client.log", recorder)
    client = await connected_client(ha, request_timeout=0.2)
    try:
        ha.command_delay = 1.0
        key = await client.subscribe(
            lambda _e: None,
            command_type="subscribe_entities",
            entity_ids=["light.kitchen_main"],
        )
        assert key in client._subscriptions  # noqa: SLF001
        assert recorder.count("ha_subscribe_deferred") == 1
    finally:
        ha.command_delay = 0.0
        await client.stop()


async def test_the_store_filters_a_bad_id_and_keeps_streaming(ha: MockHA, monkeypatch) -> None:
    """One malformed id must not cost every panel its state stream."""
    ha.strict_entity_ids = True
    recorder = RecordingLog()
    monkeypatch.setattr("homeframe.ha.states.log", recorder)
    client = HAClient(initial_backoff=0.01, max_backoff=0.05)
    client.configure(ha.http_url, VALID_TOKEN)
    states = StateStore(client)
    client.on_connect(states.on_ha_connected)
    await client.start()
    assert await client.wait_connected(timeout=5)
    received: list[dict] = []
    states.listen(received.append)
    try:
        await states.acquire({"binary_sensor.Kitchen-Presence", "light.kitchen_main"})
        assert states.subscribed_entities == frozenset({"light.kitchen_main"})
        rejected = recorder.events("entity_ids_rejected")
        assert rejected == [{"entity_ids": ["binary_sensor.Kitchen-Presence"]}]

        await ha.set_state("light.kitchen_main", "off")
        await asyncio.sleep(0.1)
        assert any("light.kitchen_main" in changes for changes in received)

        # A later interest change does not repeat the line for the same set.
        await states.acquire({"switch.kitchen_kettle"})
        await asyncio.sleep(0.1)
        assert recorder.count("entity_ids_rejected") == 1

        ha.commands_received.clear()
        await reconnect(ha, client)
        kinds = Counter(command["type"] for command in ha.commands_received)
        assert kinds["subscribe_entities"] == 2  # the re-issue, then the fresh one
        assert kinds["unsubscribe_events"] == 1  # and the re-issue is dropped
        assert len(client._subscriptions) == 1  # noqa: SLF001
        assert client.live_subscription_count == 1
    finally:
        await client.stop()


async def test_subscribed_entities_never_reports_a_set_nothing_streams(
    ha: MockHA, monkeypatch
) -> None:
    """A failed subscribe used to leave `subscribed_entities` describing the
    desired set, which is an assertion surface that lies."""
    recorder = RecordingLog()
    monkeypatch.setattr("homeframe.ha.states.log", recorder)
    client = HAClient(initial_backoff=0.01, max_backoff=0.05)
    client.configure(ha.http_url, VALID_TOKEN)
    states = StateStore(client)
    await client.start()
    assert await client.wait_connected(timeout=5)
    try:
        ha.fail_command_types = {"subscribe_entities"}
        await states.acquire({"light.kitchen_main"})
        assert states.subscribed_entities == frozenset()
        failed = recorder.events("subscribe_entities_failed")
        assert failed and failed[-1]["entity_count"] == 1
        assert recorder.levels("subscribe_entities_failed") == ["error"]
    finally:
        ha.fail_command_types = set()
        await client.stop()


async def test_ha_ready_reports_the_settled_subscription_count(ha: MockHA, monkeypatch) -> None:
    """The settled number is the assertion surface for the leak: the same N
    at boot and after every reconnect, with `live` equal to it."""
    recorder = RecordingLog()
    monkeypatch.setattr("homeframe.ha.client.log", recorder)
    client = HAClient(initial_backoff=0.01, max_backoff=0.05)
    client.configure(ha.http_url, VALID_TOKEN)
    states = StateStore(client)
    client.on_connect(states.on_ha_connected)
    await client.start()
    assert await client.wait_connected(timeout=5)
    assert await client.wait_ready(timeout=5)
    try:
        await states.acquire({"light.kitchen_main"})
        await reconnect(ha, client)
        await reconnect(ha, client)
        lines = recorder.events("ha_ready")
        assert len(lines) == 3
        assert lines[0] == {"subscriptions": 0, "live": 0}
        assert lines[1] == {"subscriptions": 1, "live": 1}
        assert lines[2] == {"subscriptions": 1, "live": 1}
    finally:
        await client.stop()


async def test_pending_commands_fail_fast_on_disconnect(ha: MockHA) -> None:
    """A command in flight when the socket dies must raise, not hang."""
    ha.command_delay = 5.0
    client = await connected_client(ha, request_timeout=10.0)
    try:
        pending = asyncio.create_task(client.send_command("get_states"))
        await asyncio.sleep(0.05)
        await ha.drop_all_connections()

        with pytest.raises(HANotConnected):
            await asyncio.wait_for(pending, timeout=2)
    finally:
        ha.command_delay = 0.0
        await client.stop()


# --- FR-HA-2: exactly one upstream connection ------------------------------


async def test_only_one_upstream_connection_regardless_of_consumers(ha: MockHA) -> None:
    """The M0 gate: N panels must not mean N connections to HA."""
    client = await connected_client(ha)
    try:
        # Ten independent consumers, as ten panels would be.
        keys = [await client.subscribe(lambda _e: None) for _ in range(10)]
        await asyncio.gather(*(client.send_command("get_states") for _ in range(10)))

        assert ha.live_connections == 1
        assert len(keys) == 10
    finally:
        await client.stop()


async def test_start_is_idempotent(ha: MockHA) -> None:
    """Calling start() twice must not open a second socket."""
    client = await connected_client(ha)
    try:
        await client.start()
        await client.start()
        await asyncio.sleep(0.1)
        assert ha.live_connections == 1
    finally:
        await client.stop()


# --- adversarial ----------------------------------------------


@pytest.mark.adversarial
async def test_malformed_frame_does_not_kill_the_connection(ha: MockHA) -> None:
    """HA sending one bad frame must not drop every panel."""
    client = await connected_client(ha)
    try:
        ha.send_malformed_frame = True
        with pytest.raises((HACommandError, Exception)):
            await asyncio.wait_for(client.send_command("get_states"), timeout=2)
        ha.send_malformed_frame = False

        assert client.is_connected
        states = await client.send_command("get_states")
        assert isinstance(states, list)
    finally:
        await client.stop()


@pytest.mark.adversarial
async def test_slow_ha_times_out_rather_than_hanging(ha: MockHA) -> None:
    from homeframe.ha.errors import HAConnectionError

    ha.command_delay = 2.0
    client = await connected_client(ha, request_timeout=0.2)
    try:
        with pytest.raises(HAConnectionError, match="did not answer"):
            await client.send_command("get_states")
    finally:
        ha.command_delay = 0.0
        await client.stop()


@pytest.mark.adversarial
async def test_repeated_drops_do_not_leak_connections(ha: MockHA) -> None:
    """Flapping HA must not accumulate sockets (resource exhaustion)."""
    client = await connected_client(ha)
    try:
        for _ in range(5):
            await ha.drop_all_connections()
            await asyncio.sleep(0.02)
            assert await client.wait_connected(timeout=5)
        await asyncio.sleep(0.1)
        assert ha.live_connections == 1
    finally:
        await client.stop()


@pytest.mark.adversarial
async def test_stop_is_clean_while_reconnecting() -> None:
    """Shutting down mid-backoff must not raise or leave a task running."""
    client = HAClient(initial_backoff=0.05, max_backoff=0.1)
    client.configure("http://127.0.0.1:1", VALID_TOKEN)
    await client.start()
    await asyncio.sleep(0.1)
    await client.stop()
    assert client.state is ConnectionState.DISCONNECTED


# --- setup wizard "Test connection" (FR-HA-1) ------------------------------


async def test_test_connection_success(ha: MockHA) -> None:
    result = await check_connection(ha.http_url, VALID_TOKEN)
    assert result == {"ok": True, "ha_version": "2025.7.0"}


async def test_test_connection_invalid_token(ha: MockHA) -> None:
    result = await check_connection(ha.http_url, "nope")
    assert result["ok"] is False
    assert "Invalid access token" in result["error"]


async def test_test_connection_unreachable() -> None:
    result = await check_connection("http://127.0.0.1:1", VALID_TOKEN, timeout=1)
    assert result["ok"] is False
    assert "Could not reach" in result["error"] or "Timed out" in result["error"]


@pytest.mark.adversarial
@pytest.mark.parametrize(
    "bad_url",
    ["", "   ", "file:///etc/passwd", "javascript:alert(1)", "http://", "not a url at all"],
)
async def test_test_connection_rejects_bad_urls(bad_url: str) -> None:
    """Never raises — the wizard must always get a message (FR-HA-1)."""
    result = await check_connection(bad_url, VALID_TOKEN, timeout=1)
    assert result["ok"] is False
    assert isinstance(result["error"], str) and result["error"]


async def test_test_connection_does_not_disturb_the_live_client(ha: MockHA) -> None:
    """Validating a candidate token must not drop the panels' connection."""
    client = await connected_client(ha)
    try:
        await check_connection(ha.http_url, "some-other-token")
        await asyncio.sleep(0.05)
        assert client.is_connected
        assert ha.live_connections == 1
    finally:
        await client.stop()
