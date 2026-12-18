"""Panel Assistant, through the entities its Home Assistant integration makes.

Panel Assistant's app talks only to its own Home Assistant integration, over a
connection made for that pair. What it offers everyone else is entities, on
one Home Assistant device per panel (integration `panel_assistant`):

- `light.<panel>_screen`: off puts the screen to sleep, on wakes it, its
  brightness is the backlight (0..255);
- `button.<panel>_reload_dashboard`: reloads the page;
- `sensor.<panel>_panel_assistant_version` and `sensor.<panel>_status`.

So that is what this adapter drives, with Home Assistant's own services. A
panel shows Home Assistant dashboards only (its `Navigate` and `Home
dashboard` entities take a dashboard path, never another site's address), so
pointing it at a Homeframe board is the one thing it cannot do: the catalog
says so (kiosk/apps.py), and the admin offers the Homeframe app instead.

Entities are found by device and by the end of their id or unique id, which
Home Assistant builds from the integration's English entity names. An entity
someone renamed by hand is still found by its unique id.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeframe.kiosk.adapter import KioskAdapter, KioskError, KioskStatus, clamp_percent
from homeframe.kiosk.apps import APPS

PLATFORM = "panel_assistant"

NOT_CONNECTED = "Homeframe is not connected to Home Assistant, which Panel Assistant needs."
NO_SCREEN = (
    "Home Assistant has no Panel Assistant screen for this panel. Turn on the panel's "
    "Screen entity in Panel Assistant's settings."
)

#: role -> (domain, endings of the entity id or unique id that name it)
ROLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "screen": ("light", ("_screen", "screen")),
    "reload": ("button", ("_reload_dashboard", "_reload", "reload")),
    "version": ("sensor", ("_panel_assistant_version", "panel_assistant_version")),
    "status": ("sensor", ("_status",)),
}


@dataclass(frozen=True)
class PanelEntities:
    device_id: str
    name: str | None
    screen: str | None = None
    reload: str | None = None
    version: str | None = None
    status: str | None = None

    def ids(self) -> list[str]:
        return [e for e in (self.screen, self.reload, self.version, self.status) if e]


def _role(entity: Any) -> str | None:
    entity_id = str(getattr(entity, "entity_id", ""))
    unique = str(getattr(entity, "unique_id", "") or "")
    domain = entity_id.split(".", 1)[0]
    for role, (want_domain, endings) in ROLES.items():
        if domain != want_domain:
            continue
        if any(entity_id.endswith(end) or unique.endswith(end) for end in endings):
            return role
    return None


class HomeAssistantKiosks:
    """Panel Assistant devices as Home Assistant knows them, and their entities.

    Also the Home Assistant side Kiosk Satellite is reached through
    (kiosk/kiosk_satellite.py): states, services and the registry.
    """

    def __init__(self, ha, registry, states, services) -> None:
        self._ha = ha
        self._registry = registry
        self._states = states
        self._services = services
        self._acquired: set[str] = set()

    @property
    def connected(self) -> bool:
        return bool(getattr(self._ha, "is_connected", False))

    def snapshot(self):
        """Home Assistant's registry as last read (entities and devices)."""
        return self._registry.snapshot

    def panels(self) -> dict[str, PanelEntities]:
        snapshot = self._registry.snapshot
        found: dict[str, dict[str, Any]] = {}
        for entity in snapshot.entities.values():
            if getattr(entity, "platform", "") != PLATFORM or not entity.device_id:
                continue
            if getattr(entity, "disabled", False):
                continue
            slot = found.setdefault(
                entity.device_id, {"device_id": entity.device_id, "name": entity.device_name}
            )
            role = _role(entity)
            if role and role not in slot:
                slot[role] = entity.entity_id
        return {device_id: PanelEntities(**slot) for device_id, slot in found.items()}

    def panel(self, device_id: str) -> PanelEntities | None:
        return self.panels().get(device_id)

    async def watch(self, entity_ids: list[str]) -> None:
        """Ask for these entities' states once; the store keeps them current."""
        new = [e for e in entity_ids if e not in self._acquired]
        if new:
            self._acquired.update(new)
            await self._states.acquire(new)

    def state(self, entity_id: str | None) -> dict[str, Any] | None:
        return self._states.get(entity_id) if entity_id else None

    async def call(self, domain: str, service: str, entity_id: str, data: dict | None = None,
                   *, caller: str) -> None:
        result = await self._services.call(
            domain, service, service_data=data or {}, target={"entity_id": entity_id},
            caller=caller,
        )
        if not result.ok:
            raise KioskError(f"Home Assistant refused it: {result.error}")


class PanelAssistantAdapter(KioskAdapter):
    def __init__(self, ha: HomeAssistantKiosks, device_id: str) -> None:
        super().__init__(APPS["panel_assistant"])
        self._ha = ha
        self.device_id = device_id

    def _entities(self) -> PanelEntities:
        if not self._ha.connected:
            raise KioskError(NOT_CONNECTED)
        entities = self._ha.panel(self.device_id)
        if entities is None or entities.screen is None:
            raise KioskError(NO_SCREEN)
        return entities

    async def status(self) -> KioskStatus:
        try:
            entities = self._entities()
        except KioskError as exc:
            return KioskStatus(online=False, reason=str(exc))
        await self._ha.watch(entities.ids())
        screen = self._ha.state(entities.screen)
        said = (screen or {}).get("state")
        if said in (None, "unavailable", "unknown"):
            return KioskStatus(
                online=False,
                reason=(
                    "Home Assistant says the panel is unavailable. "
                    "It may be off or off the network."
                ),
                device_name=entities.name,
            )
        attributes = (screen or {}).get("attributes") or {}
        raw = attributes.get("brightness")
        version = (self._ha.state(entities.version) or {}).get("state")
        return KioskStatus(
            online=True,
            app_version=None if version in (None, "unavailable", "unknown") else str(version)[:64],
            screen_on=said == "on",
            brightness=(
                None
                if said != "on" or clamp_percent(raw) is None
                else max(0, min(100, round(float(raw) * 100 / 255)))
            ),
            device_name=entities.name,
        )

    def _caller(self) -> str:
        return f"kiosk:{self.device_id[:24]}"

    async def screen(self, on: bool) -> None:
        entities = self._entities()
        await self._ha.call(
            "light", "turn_on" if on else "turn_off", entities.screen or "", caller=self._caller()
        )

    async def brightness(self, percent: int) -> None:
        entities = self._entities()
        await self._ha.call(
            "light", "turn_on", entities.screen or "",
            {"brightness_pct": max(1, min(100, int(percent)))}, caller=self._caller(),
        )

    async def reload(self) -> None:
        entities = self._entities()
        if entities.reload is None:
            raise KioskError(
                "Home Assistant has no Reload dashboard button for this panel."
            )
        await self._ha.call("button", "press", entities.reload, caller=self._caller())
