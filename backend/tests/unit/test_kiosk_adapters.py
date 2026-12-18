"""The kiosk app adapters against what each app really says (#51).

Every app's messages are recorded in tests/fixtures/kiosk (their sources are
in that folder's README): the adapters are read against those and their
commands checked against the apps' documented topics and payloads. Nothing
here reaches a device.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from homeframe.features.help import help_dir
from homeframe.ha.registry import EntityInfo, RegistrySnapshot
from homeframe.kiosk import apps
from homeframe.kiosk.adapter import KioskError, KioskUnsupported, same_origin
from homeframe.kiosk.mqtt import (
    FreeKioskAdapter,
    KioskMqtt,
    TouchKioAdapter,
    WallPanelAdapter,
)
from homeframe.kiosk.panel_assistant import HomeAssistantKiosks, PanelAssistantAdapter

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kiosk"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


class FakeBroker:
    """The slice of mqtt/bridge.py the hub uses: listen, send, connected."""

    def __init__(self, connected: bool = True) -> None:
        self.connected = connected
        self.listeners: dict[str, tuple[list[str], object]] = {}
        self.sent: list[tuple[str, str]] = []

    def listen(self, key, topics, handler) -> None:
        self.listeners[key] = (list(topics), handler)

    def send(self, topic, payload, *, retain=False) -> bool:
        if not self.connected:
            return False
        assert retain is False, "a command is never retained"
        self.sent.append((topic, payload))
        return True

    def deliver(self, topic: str, payload: str) -> None:
        for _key, (_topics, handler) in self.listeners.items():
            handler(topic, payload)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def hub_with(name: str, *, connected: bool = True, clock: Clock | None = None):
    broker = FakeBroker(connected)
    hub = KioskMqtt(broker, clock=clock or Clock())
    hub.start()
    recorded = fixture(name)
    for topic, payload in recorded["messages"].items():
        broker.deliver(topic, payload)
    return broker, hub, recorded["root"]


# --- the catalog -------------------------------------------------------------


def test_every_app_says_why_for_what_it_cannot_do() -> None:
    for app in apps.APPS.values():
        for capability in apps.CAPABILITIES:
            if capability not in app.can:
                assert app.missing.get(capability), f"{app.id}: no words for {capability}"


def test_every_app_has_a_help_article() -> None:
    where = help_dir()
    assert where is not None
    for app in apps.APPS.values():
        assert (where / f"{app.help}.md").is_file(), f"{app.id}: docs/help/{app.help}.md"


def test_the_catalog_serves_each_capability_with_its_note() -> None:
    listed = {entry["id"]: entry for entry in apps.catalog()}
    assert set(listed) == {
        "fully", "freekiosk", "kiosk_satellite", "panel_assistant", "touchkio", "wallpanel"
    }
    pa = listed["panel_assistant"]["capabilities"]
    assert pa["set_url"]["available"] is False
    assert "Home Assistant dashboards" in pa["set_url"]["note"]
    assert listed["wallpanel"]["capabilities"]["screen_off"]["available"] is False
    assert listed["touchkio"]["android"] is False
    assert listed["freekiosk"]["android"] is True


def test_same_origin_ignores_the_path_and_the_token() -> None:
    assert same_origin("http://hf.example.com:8080/dashboards/x", "http://hf.example.com:8080/panel?token=a")
    assert not same_origin("http://192.0.2.10:8123/lovelace/0", "http://hf.example.com:8080/panel")
    assert not same_origin("", "http://hf.example.com/panel")


# --- FreeKiosk -------------------------------------------------------------


async def test_freekiosk_status_reads_its_state() -> None:
    _broker, hub, root = hub_with("freekiosk")
    status = await FreeKioskAdapter(hub, root).status()
    assert status.online is True
    assert status.app_version == "1.2.12"
    assert status.battery_level == 85
    assert status.charging is True
    assert status.screen_on is True
    assert status.brightness == 75
    assert status.current_url == "http://192.0.2.244:8123/lovelace/0"


async def test_freekiosk_commands_use_its_documented_topics() -> None:
    broker, hub, root = hub_with("freekiosk")
    adapter = FreeKioskAdapter(hub, root)
    await adapter.set_url("http://hf.example.com/panel?token=t", durable=True)
    await adapter.set_url("http://hf.example.com/dashboards/a", durable=False)
    await adapter.screen(False)
    await adapter.screen(True)
    await adapter.brightness(40)
    await adapter.reload()
    assert broker.sent == [
        ("freekiosk/lobby/set/mode",
         json.dumps({"mode": "webview", "url": "http://hf.example.com/panel?token=t"})),
        ("freekiosk/lobby/set/url", "http://hf.example.com/dashboards/a"),
        ("freekiosk/lobby/set/screen", "OFF"),
        ("freekiosk/lobby/set/screen", "ON"),
        ("freekiosk/lobby/set/brightness", "40"),
        ("freekiosk/lobby/set/reload", "PRESS"),
    ]


async def test_freekiosk_offline_is_its_last_will() -> None:
    broker, hub, root = hub_with("freekiosk")
    broker.deliver("freekiosk/lobby/availability", "offline")
    status = await FreeKioskAdapter(hub, root).status()
    assert status.online is False
    assert "offline" in status.reason


async def test_a_state_without_availability_counts_only_while_fresh() -> None:
    clock = Clock()
    broker = FakeBroker()
    hub = KioskMqtt(broker, clock=clock)
    hub.start()
    broker.deliver("freekiosk/den/state", fixture("freekiosk")["messages"]["freekiosk/lobby/state"])
    adapter = FreeKioskAdapter(hub, "freekiosk/den")
    assert (await adapter.status()).online is True
    clock.now += 600
    assert (await adapter.status()).online is False


async def test_a_never_heard_app_says_where_to_look() -> None:
    _broker, hub, _root = hub_with("freekiosk")
    status = await FreeKioskAdapter(hub, "freekiosk/elsewhere").status()
    assert status.online is False
    assert "MQTT" in status.reason


async def test_without_a_broker_commands_fail_in_words() -> None:
    _broker, hub, root = hub_with("freekiosk", connected=False)
    with pytest.raises(KioskError, match="MQTT broker"):
        await FreeKioskAdapter(hub, root).reload()
    status = await FreeKioskAdapter(hub, "freekiosk/other").status()
    assert "MQTT broker" in status.reason


# --- TouchKio -------------------------------------------------------------


async def test_touchkio_status_reads_its_entities() -> None:
    _broker, hub, root = hub_with("touchkio")
    status = await TouchKioAdapter(hub, root).status()
    assert status.online is True
    assert status.app_version == "1.4.2"
    assert status.screen_on is True
    assert status.brightness == 80
    assert status.battery_level == 64
    assert status.current_url == "http://192.0.2.10:8123/lovelace/0"


async def test_touchkio_terminated_is_offline() -> None:
    broker, hub, root = hub_with("touchkio")
    broker.deliver(f"{root}/kiosk/state", "Terminated")
    assert (await TouchKioAdapter(hub, root).status()).online is False


async def test_touchkio_commands_use_its_topics() -> None:
    broker, hub, root = hub_with("touchkio")
    adapter = TouchKioAdapter(hub, root)
    await adapter.set_url("http://hf.example.com/panel?token=t")
    await adapter.screen(False)
    await adapter.brightness(0)
    await adapter.reload()
    assert broker.sent == [
        (f"{root}/page_url/set", "http://hf.example.com/panel?token=t"),
        (f"{root}/display/power/set", "OFF"),
        (f"{root}/display/brightness/set", "1"),
        (f"{root}/refresh/execute", "PRESS"),
    ]


# --- WallPanel -------------------------------------------------------------


async def test_wallpanel_status_scales_its_brightness() -> None:
    _broker, hub, root = hub_with("wallpanel")
    status = await WallPanelAdapter(hub, root).status()
    assert status.online is True
    assert status.brightness == 80  # 204 of 255
    assert status.battery_level == 39
    assert status.charging is True
    assert status.screen_on is True
    # Its `currentUrl` is the launch URL, not the page: never read as one.
    assert status.current_url is None


async def test_wallpanel_commands_are_its_json() -> None:
    broker, hub, root = hub_with("wallpanel")
    adapter = WallPanelAdapter(hub, root)
    await adapter.set_url("http://hf.example.com/panel?token=t")
    await adapter.screen(True)
    await adapter.brightness(50)
    await adapter.reload()
    assert [json.loads(payload) for _topic, payload in broker.sent] == [
        {"url": "http://hf.example.com/panel?token=t"},
        {"wake": True},
        {"brightness": 128},
        {"reload": True},
    ]
    assert {topic for topic, _ in broker.sent} == {f"{root}/command"}


async def test_wallpanel_cannot_turn_its_screen_off() -> None:
    broker, hub, root = hub_with("wallpanel")
    with pytest.raises(KioskUnsupported, match="display timeout"):
        await WallPanelAdapter(hub, root).screen(False)
    assert broker.sent == []


# --- the hub ----------------------------------------------------------------


def test_the_hub_finds_every_app_on_the_broker() -> None:
    broker = FakeBroker()
    hub = KioskMqtt(broker)
    hub.start()
    for name in ("freekiosk", "touchkio", "wallpanel"):
        for topic, payload in fixture(name)["messages"].items():
            broker.deliver(topic, payload)
    assert hub.roots() == {
        "freekiosk/lobby": "freekiosk",
        "touchkio/rpi_A1B2C3": "touchkio",
        "wallpanel/mywallpanel": "wallpanel",
    }


def test_the_hub_ignores_other_topics_and_huge_payloads() -> None:
    broker = FakeBroker()
    hub = KioskMqtt(broker)
    hub.start()
    broker.deliver("freekiosk/lobby/image/screenshot", "x")
    broker.deliver("freekiosk/lobby/state", "{" + "x" * 20000 + "}")
    broker.deliver("frigate/events", "{}")
    assert hub.roots() == {}


async def test_a_custom_topic_root_is_followed() -> None:
    broker = FakeBroker()
    hub = KioskMqtt(broker)
    hub.start()
    hub.follow("freekiosk", "house/kiosks/hall")
    assert broker.listeners["kiosk:house/kiosks/hall"][0] == [
        "house/kiosks/hall/availability",
        "house/kiosks/hall/state",
    ]
    broker.deliver("house/kiosks/hall/availability", "online")
    assert (await FreeKioskAdapter(hub, "house/kiosks/hall").status()).online is True
    hub.unfollow("house/kiosks/hall")
    assert broker.listeners["kiosk:house/kiosks/hall"][0] == []


# --- Panel Assistant ---------------------------------------------------------


class FakeRegistry:
    def __init__(self, recorded: dict) -> None:
        self._snapshot = RegistrySnapshot()
        for entry in recorded["entities"]:
            entity_id = entry["entity_id"]
            self._snapshot.entities[entity_id] = EntityInfo(
                entity_id=entity_id,
                domain=entity_id.split(".", 1)[0],
                name=entity_id,
                area_id=None,
                area_name=None,
                device_id=recorded["device_id"],
                device_name=recorded["device_name"],
                device_class=None,
                unit_of_measurement=None,
                icon=None,
                entity_category=None,
                disabled=False,
                hidden=False,
                platform="panel_assistant",
                unique_id=entry["unique_id"],
            )

    @property
    def snapshot(self) -> RegistrySnapshot:
        return self._snapshot


class FakeStates:
    def __init__(self, states: dict) -> None:
        self.states = states
        self.acquired: list[list[str]] = []

    async def acquire(self, ids) -> None:
        self.acquired.append(list(ids))

    def get(self, entity_id):
        return self.states.get(entity_id)


class Result:
    def __init__(self, ok: bool, error: str | None = None) -> None:
        self.ok = ok
        self.error = error


class FakeServices:
    def __init__(self, ok: bool = True) -> None:
        self.calls: list[tuple] = []
        self.ok = ok

    async def call(self, domain, service, *, service_data, target, caller):
        self.calls.append((domain, service, service_data, target["entity_id"]))
        return Result(self.ok, None if self.ok else "Entity not found")


class FakeHA:
    is_connected = True


def panel_assistant(ok: bool = True, connected: bool = True):
    recorded = fixture("panel_assistant")
    ha = FakeHA()
    ha.is_connected = connected
    states = FakeStates(recorded["states"])
    services = FakeServices(ok)
    kiosks = HomeAssistantKiosks(ha, FakeRegistry(recorded), states, services)
    return kiosks, states, services, recorded["device_id"]


async def test_panel_assistant_snapshot_reads_the_registry_property() -> None:
    kiosks, _states, _services, _device_id = panel_assistant()
    assert kiosks.snapshot().entities


async def test_panel_assistant_is_found_by_its_entities() -> None:
    kiosks, _states, _services, device_id = panel_assistant()
    found = kiosks.panel(device_id)
    assert found.screen == "light.hall_panel_screen"
    assert found.reload == "button.hall_panel_reload_dashboard"
    assert found.version == "sensor.hall_panel_panel_assistant_version"
    assert found.status == "sensor.hall_panel_status"


async def test_panel_assistant_status_reads_the_screen_light() -> None:
    kiosks, states, _services, device_id = panel_assistant()
    adapter = PanelAssistantAdapter(kiosks, device_id)
    status = await adapter.status()
    assert status.online is True
    assert status.screen_on is True
    assert status.brightness == 75  # 191 of 255
    assert status.app_version == "2.6.0"
    assert status.battery_level is None
    # Asked for once, however often it is polled.
    await adapter.status()
    assert len(states.acquired) == 1


async def test_panel_assistant_unavailable_is_offline() -> None:
    kiosks, states, _services, device_id = panel_assistant()
    states.states["light.hall_panel_screen"]["state"] = "unavailable"
    status = await PanelAssistantAdapter(kiosks, device_id).status()
    assert status.online is False
    assert "unavailable" in status.reason


async def test_panel_assistant_commands_are_home_assistant_services() -> None:
    kiosks, _states, services, device_id = panel_assistant()
    adapter = PanelAssistantAdapter(kiosks, device_id)
    await adapter.screen(False)
    await adapter.screen(True)
    await adapter.brightness(30)
    await adapter.reload()
    assert services.calls == [
        ("light", "turn_off", {}, "light.hall_panel_screen"),
        ("light", "turn_on", {}, "light.hall_panel_screen"),
        ("light", "turn_on", {"brightness_pct": 30}, "light.hall_panel_screen"),
        ("button", "press", {}, "button.hall_panel_reload_dashboard"),
    ]


async def test_panel_assistant_cannot_show_another_page() -> None:
    kiosks, _states, services, device_id = panel_assistant()
    with pytest.raises(KioskUnsupported, match="Home Assistant dashboards"):
        await PanelAssistantAdapter(kiosks, device_id).set_url("http://hf.example.com/panel")
    assert services.calls == []


async def test_panel_assistant_says_why_when_home_assistant_is_away() -> None:
    kiosks, _states, _services, device_id = panel_assistant(connected=False)
    status = await PanelAssistantAdapter(kiosks, device_id).status()
    assert status.online is False
    assert "Home Assistant" in status.reason
    unknown = await PanelAssistantAdapter(panel_assistant()[0], "nope").status()
    assert "Screen entity" in unknown.reason


async def test_a_refused_service_call_is_an_error_in_words() -> None:
    kiosks, _states, _services, device_id = panel_assistant(ok=False)
    with pytest.raises(KioskError, match="refused"):
        await PanelAssistantAdapter(kiosks, device_id).reload()
