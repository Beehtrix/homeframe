"""Kiosk Satellite behind the kiosk adapter interface (#84).

Its ESPHome entities are played from tests/fixtures/kiosk/kiosk_satellite.json
(the names its documentation lists) on fake Home Assistant registry, state
and service objects, and its remote admin by an httpx MockTransport that
answers `POST /api/login` and `POST /api/commands/loadUrl` as its Remote API
documentation says. Nothing here reaches a device.
"""

from __future__ import annotations

import json

import httpx
import pytest

from homeframe.ha.registry import DeviceInfo, EntityInfo, RegistrySnapshot
from homeframe.kiosk import apps
from homeframe.kiosk import kiosk_satellite as ks
from homeframe.kiosk.adapter import KioskError, KioskUnsupported
from homeframe.kiosk.panel_assistant import HomeAssistantKiosks
from tests.unit.test_kiosk_adapters import FakeHA, FakeServices, FakeStates, fixture

PASSWORD = "correct horse"
TOKEN = "ks-token-1"


class SatelliteRegistry:
    """Home Assistant's registry with one recorded ESPHome device in it."""

    def __init__(self, recorded: dict, *, manufacturer: str | None = None,
                 skip: tuple[str, ...] = ()) -> None:
        self._snapshot = RegistrySnapshot()
        device_id = recorded["device_id"]
        self._snapshot.devices[device_id] = DeviceInfo(
            device_id=device_id, name=recorded["device_name"], area_id=None,
            manufacturer=manufacturer,
        )
        for entry in recorded["entities"]:
            entity_id = entry["entity_id"]
            if any(entity_id.endswith(end) for end in skip):
                continue
            self._snapshot.entities[entity_id] = EntityInfo(
                entity_id=entity_id,
                domain=entity_id.split(".", 1)[0],
                name=entity_id,
                area_id=None,
                area_name=None,
                device_id=device_id,
                device_name=recorded["device_name"],
                device_class=None,
                unit_of_measurement=None,
                icon=None,
                entity_category=None,
                disabled=False,
                hidden=False,
                platform="esphome",
                unique_id=entry["unique_id"],
            )

    @property
    def snapshot(self) -> RegistrySnapshot:
        return self._snapshot


def satellite(ok: bool = True, connected: bool = True, **registry):
    recorded = fixture("kiosk_satellite")
    ha = FakeHA()
    ha.is_connected = connected
    states = FakeStates(json.loads(json.dumps(recorded["states"])))
    services = FakeServices(ok)
    kiosks = HomeAssistantKiosks(ha, SatelliteRegistry(recorded, **registry), states, services)
    return kiosks, states, services, recorded["device_id"]


class FakeRemoteAdmin:
    """Kiosk Satellite's remote admin, as its Remote API documentation has it."""

    def __init__(self, password: str = PASSWORD) -> None:
        self.password = password
        self.requests: list[tuple[str, str, dict, str | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.requests.append(
            (str(request.url.host), request.url.path, body, request.headers.get("authorization"))
        )
        if request.url.path == "/api/login":
            if body.get("password") != self.password:
                return httpx.Response(401, json={"error": "invalid password"})
            return httpx.Response(200, json={"token": TOKEN})
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"error": "unauthorized"})
        if request.url.path.startswith("/api/commands/"):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)


@pytest.fixture
def remote(monkeypatch) -> FakeRemoteAdmin:
    admin = FakeRemoteAdmin()
    monkeypatch.setattr(ks, "transport", httpx.MockTransport(admin))
    return admin


# --- the catalog -------------------------------------------------------------


def test_the_catalog_says_how_its_page_is_sent() -> None:
    entry = {app["id"]: app for app in apps.catalog()}["kiosk_satellite"]
    assert entry["transport"] == "home_assistant"
    assert all(c["available"] for c in entry["capabilities"].values())
    assert "remote admin" in entry["capabilities"]["set_url"]["note"]
    assert "custom page" in entry["capabilities"]["set_url"]["note"]
    assert entry["handles"] == ["voice", "speaker"]
    assert entry["durable_url"] is False
    assert entry["help"] == "kiosk-satellite"
    assert "kiosk_satellite" in apps.ADOPTED


# --- found in Home Assistant ---------------------------------------------------


def test_it_is_found_by_its_documented_entities() -> None:
    kiosks, _states, _services, device_id = satellite()
    found = ks.satellites(kiosks)[device_id]
    assert found.screen == "light.ks_kitchen_tablet_screen"
    assert found.reload == "button.ks_kitchen_tablet_reload_page"
    assert found.page == "sensor.ks_kitchen_tablet_current_page"
    assert found.version == "sensor.ks_kitchen_tablet_app_version"
    assert found.battery == "sensor.ks_kitchen_tablet_battery"
    assert found.charging == "binary_sensor.ks_kitchen_tablet_charging"
    assert found.admin == "sensor.ks_kitchen_tablet_remote_admin"
    assert found.voice == "assist_satellite.ks_kitchen_tablet_assist_satellite"
    assert found.speaker == "media_player.ks_kitchen_tablet"


def test_another_esphome_device_is_not_taken_for_it() -> None:
    # A Screen light alone (an ESPHome display) is not Kiosk Satellite...
    kiosks, *_ = satellite(skip=("_current_page",))
    assert ks.satellites(kiosks) == {}
    # ...unless Home Assistant names its maker after Kiosk Satellite's project.
    kiosks, *_ = satellite(skip=("_current_page",), manufacturer="kiosk_satellite")
    assert len(ks.satellites(kiosks)) == 1


def test_where_its_remote_admin_is() -> None:
    kiosks, states, _services, device_id = satellite()
    entities = ks.satellites(kiosks)[device_id]
    assert ks.remote_base(kiosks, entities) == "http://192.0.2.40:2324"
    states.states["sensor.ks_kitchen_tablet_remote_admin"]["state"] = "disabled"
    assert ks.remote_base(kiosks, entities) == "http://192.0.2.40:2324"  # from its IPv4 address
    assert ks.admin_base("192.0.2.41") == "http://192.0.2.41:2324"
    assert ks.admin_base("192.0.2.41:9000") == "http://192.0.2.41:9000"
    assert ks.admin_base("https://kiosk.example.com") == "https://kiosk.example.com"
    assert ks.admin_base("https://192.0.2.41:2324/#overview") == "https://192.0.2.41:2324"
    for bad in ("", "disabled", "ftp://192.0.2.41", "http://user@192.0.2.41", "two words"):
        assert ks.admin_base(bad) is None


# --- status and commands through Home Assistant -----------------------------------


async def test_status_reads_its_entities() -> None:
    kiosks, states, _services, device_id = satellite()
    adapter = ks.KioskSatelliteAdapter(kiosks, device_id)
    status = await adapter.status()
    assert status.online is True
    assert status.screen_on is True
    assert status.brightness == 50  # 128 of 255
    assert status.app_version == "1.42.0"
    assert status.battery_level == 64
    assert status.charging is True
    assert status.current_url == "http://192.0.2.10:8123/lovelace/0"
    assert status.voice_entity == "assist_satellite.ks_kitchen_tablet_assist_satellite"
    assert status.speaker_entity == "media_player.ks_kitchen_tablet"
    assert status.sets_page is False
    await adapter.status()
    assert len(states.acquired) == 1


async def test_unavailable_is_offline_and_says_why() -> None:
    kiosks, states, _services, device_id = satellite()
    states.states["light.ks_kitchen_tablet_screen"]["state"] = "unavailable"
    status = await ks.KioskSatelliteAdapter(kiosks, device_id).status()
    assert status.online is False
    assert "unavailable" in status.reason
    away = await ks.KioskSatelliteAdapter(satellite(connected=False)[0], device_id).status()
    assert "Home Assistant" in away.reason
    unknown = await ks.KioskSatelliteAdapter(kiosks, "nope").status()
    assert "Enable ESPHome" in unknown.reason


async def test_screen_brightness_and_reload_are_home_assistant_services() -> None:
    kiosks, _states, services, device_id = satellite()
    adapter = ks.KioskSatelliteAdapter(kiosks, device_id)
    await adapter.screen(False)
    await adapter.screen(True)
    await adapter.brightness(30)
    await adapter.reload()
    assert services.calls == [
        ("light", "turn_off", {}, "light.ks_kitchen_tablet_screen"),
        ("light", "turn_on", {}, "light.ks_kitchen_tablet_screen"),
        ("light", "turn_on", {"brightness_pct": 30}, "light.ks_kitchen_tablet_screen"),
        ("button", "press", {}, "button.ks_kitchen_tablet_reload_page"),
    ]


async def test_a_refused_service_call_is_an_error_in_words() -> None:
    kiosks, _states, _services, device_id = satellite(ok=False)
    with pytest.raises(KioskError, match="refused"):
        await ks.KioskSatelliteAdapter(kiosks, device_id).screen(False)


# --- the page, through its remote admin ------------------------------------------


async def test_without_its_remote_admin_it_cannot_be_sent_a_page(remote) -> None:
    kiosks, _states, _services, device_id = satellite()
    adapter = ks.KioskSatelliteAdapter(kiosks, device_id)
    assert adapter.can("set_url") is False
    assert adapter.can("screen_off") is True
    with pytest.raises(KioskUnsupported, match="custom page"):
        await adapter.set_url("http://hf.example.com/panel?token=t")
    assert remote.requests == []


async def test_login_asks_for_a_long_lived_token(remote) -> None:
    assert await ks.login("http://192.0.2.40:2324", PASSWORD) == TOKEN
    host, path, body, _auth = remote.requests[-1]
    assert (host, path) == ("192.0.2.40", "/api/login")
    assert body == {"password": PASSWORD, "ttl_days": 3650}
    with pytest.raises(KioskError, match="refused that password"):
        await ks.login("http://192.0.2.40:2324", "wrong")


async def test_an_unreachable_remote_admin_says_where_to_turn_it_on(monkeypatch) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(ks, "transport", httpx.MockTransport(refuse))
    with pytest.raises(KioskError, match="Remote Administration") as caught:
        await ks.login("http://192.0.2.40:2324", PASSWORD)
    assert PASSWORD not in str(caught.value)


async def test_the_page_is_sent_with_load_url_where_home_assistant_says(remote) -> None:
    kiosks, _states, _services, device_id = satellite()
    # Stored at adoption; the kiosk has moved since, and Home Assistant knows.
    stored = {"url": "http://192.0.2.99:2324", "token": TOKEN}
    adapter = ks.KioskSatelliteAdapter(kiosks, device_id, stored)
    assert adapter.can("set_url") is True
    assert (await adapter.status()).sets_page is True
    await adapter.set_url("http://hf.example.com/panel?token=t")
    host, path, body, auth = remote.requests[-1]
    assert (host, path) == ("192.0.2.40", "/api/commands/loadUrl")
    assert body == {"url": "http://hf.example.com/panel?token=t"}
    assert auth == f"Bearer {TOKEN}"


async def test_a_token_it_no_longer_takes_asks_for_the_password_again(remote) -> None:
    kiosks, _states, _services, device_id = satellite()
    adapter = ks.KioskSatelliteAdapter(
        kiosks, device_id, {"url": "http://192.0.2.40:2324", "token": "revoked"}
    )
    with pytest.raises(KioskError, match="password again") as caught:
        await adapter.set_url("http://hf.example.com/panel?token=secret-token")
    assert "secret-token" not in str(caught.value)


async def test_an_address_the_admin_typed_is_kept_as_typed(remote) -> None:
    kiosks, _states, _services, device_id = satellite()
    typed = {"url": "http://192.0.2.77:2324", "token": TOKEN, "typed": True}
    await ks.KioskSatelliteAdapter(kiosks, device_id, typed).set_url("http://hf.example.com/p")
    assert remote.requests[-1][0] == "192.0.2.77"


def test_the_stored_record_round_trips_and_rejects_junk() -> None:
    record = ks.remote_record("http://192.0.2.40:2324", TOKEN)
    assert ks.read_remote(record) == {
        "url": "http://192.0.2.40:2324", "token": TOKEN, "typed": False
    }
    typed = ks.read_remote(ks.remote_record("http://192.0.2.40:2324", TOKEN, typed=True))
    assert typed["typed"] is True
    for junk in (None, "", "[]", '{"url": "x"}', "not json"):
        assert ks.read_remote(junk) is None
