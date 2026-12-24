from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator

from .bridge_specs import g410_specs_for_model, spec_event_time_key, spec_event_token_key
from .const import (
    A100_DEVICE_LABEL,
    A100_MODEL,
    A100_PRO_DEVICE_LABEL,
    ACN002_DEVICE_LABEL,
    ACN002_MODEL,
    DOMAIN,
    G410_DEVICE_LABEL,
)
from .device_info import build_device_info
from .events import G410_EVENTS_DEF, LOCK_DOOR_EVENT


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    coordinators: dict[str, DataUpdateCoordinator] = data.get("g410_coordinators", {})
    entities = []

    for doorbell in data.get("g410_doorbells", []):
        did = doorbell["did"]
        coordinator = coordinators.get(did)
        if coordinator is None:
            continue
        for spec in g410_specs_for_model(G410_EVENTS_DEF, doorbell["model"]):
            entities.append(
                AqaraEvent(
                    coordinator,
                    did,
                    doorbell["deviceName"],
                    doorbell["model"],
                    spec,
                    G410_DEVICE_LABEL,
                )
            )

    for family in ("a100_pro", "acn002"):
        coordinators = data.get(f"{family}_coordinators", {})
        for lock in data.get(f"{family}_locks", []):
            did = lock["did"]
            coordinator = coordinators.get(did)
            if coordinator is None:
                continue
            model = lock["model"]
            label = {
                A100_MODEL: A100_DEVICE_LABEL,
                ACN002_MODEL: ACN002_DEVICE_LABEL,
            }.get(model, A100_PRO_DEVICE_LABEL)
            entities.append(AqaraEvent(coordinator, did, lock["deviceName"], model, LOCK_DOOR_EVENT, label))

    async_add_entities(entities)


class AqaraEvent(CoordinatorEntity, EventEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        did: str,
        device_name: str,
        model: str,
        spec: dict[str, Any],
        device_label: str,
    ) -> None:
        super().__init__(coordinator)
        self._did = did
        self._device_name = device_name
        self._device_label = device_label
        self._model = model
        self._spec = spec
        self._event_token_key = spec_event_token_key(spec)
        self._event_time_key = spec_event_time_key(spec)
        self._last_event_id: Any = None

        self._attr_translation_key = spec["translation_key"]
        self._attr_icon = spec["icon"]
        self._attr_unique_id = f"{did}_{spec['inApp']}"
        self._attr_event_types = list(spec["options"]) if "options" in spec else [spec["event_type"]]

    @property
    def device_info(self):
        return build_device_info(
            self._did,
            self._device_name,
            self._model,
            self._device_label,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._last_event_id = (self.coordinator.data or {}).get(self._event_token_key)

    @callback
    def _handle_coordinator_update(self) -> None:
        data = self.coordinator.data or {}
        event_id = data.get(self._event_token_key)
        if event_id is None or event_id == self._last_event_id:
            super()._handle_coordinator_update()
            return

        value = data.get(self._spec["key"])
        self._last_event_id = event_id
        if value is None:
            super()._handle_coordinator_update()
            return

        if "value_map" in self._spec:
            event_type = self._spec["value_map"].get(str(value))
            if event_type is None:
                return
            event_data: dict[str, Any] = {"event_id": str(event_id)}
        else:
            event_type = self._spec["event_type"]
            event_data = {"member_id": str(value)}
        event_time = data.get(self._event_time_key)
        if event_time is not None and (event_time != 0 or "value_map" not in self._spec):
            event_data["time"] = event_time
        self._trigger_event(event_type, event_data)
        self.async_write_ha_state()
