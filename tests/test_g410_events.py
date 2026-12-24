from __future__ import annotations

import importlib
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from types import ModuleType
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "custom_components.ha_aqara_devices"


class _EnumLikeMeta(type):
    def __getattr__(cls, name):
        return name.lower()

    def __call__(cls, value):
        return value


class _EnumLike(metaclass=_EnumLikeMeta):
    pass


class _Entity:
    def async_write_ha_state(self):
        self._write_count = getattr(self, "_write_count", 0) + 1


class _EventEntity(_Entity):
    def _trigger_event(self, event_type, event_attributes=None):
        events = getattr(self, "_triggered_events", [])
        events.append((event_type, event_attributes or {}))
        self._triggered_events = events


class _CoordinatorEntity(_Entity):
    def __init__(self, coordinator):
        self.coordinator = coordinator

    async def async_added_to_hass(self):
        return None

    async def async_will_remove_from_hass(self):
        return None

    def _handle_coordinator_update(self):
        return None


def _module(name: str, **attributes):
    module = ModuleType(name)
    for key, value in attributes.items():
        setattr(module, key, value)
    return module


def _import_test_modules():
    stubs = {}

    def stub(name: str, **attributes):
        module = _module(name, **attributes)
        stubs[name] = module
        return module

    custom_components = stub("custom_components")
    custom_components.__path__ = [str(ROOT / "custom_components")]
    package = stub(PACKAGE)
    package.__path__ = [str(ROOT / "custom_components" / "ha_aqara_devices")]

    stub("aiohttp", ClientSession=object, ClientTimeout=object)
    stub("homeassistant")
    stub("homeassistant.components")
    stub(
        "homeassistant.components.binary_sensor",
        BinarySensorDeviceClass=_EnumLike,
        BinarySensorEntity=_Entity,
    )
    stub(
        "homeassistant.components.sensor",
        SensorDeviceClass=_EnumLike,
        SensorEntity=_Entity,
        SensorStateClass=_EnumLike,
    )
    stub("homeassistant.components.event", EventEntity=_EventEntity)
    stub("homeassistant.config_entries", ConfigEntry=object)
    stub(
        "homeassistant.const",
        PERCENTAGE="%",
        UnitOfTemperature=_EnumLike,
    )
    stub("homeassistant.core", HomeAssistant=object, callback=lambda func: func)
    helpers = stub("homeassistant.helpers")
    entity_registry = stub(
        "homeassistant.helpers.entity_registry",
        async_entries_for_config_entry=lambda *args: [],
        async_get=lambda *args: None,
    )
    helpers.entity_registry = entity_registry
    stub("homeassistant.helpers.event", async_call_later=lambda *args: lambda: None)
    stub(
        "homeassistant.helpers.update_coordinator",
        CoordinatorEntity=_CoordinatorEntity,
        DataUpdateCoordinator=object,
    )

    class AqaraAuthError(RuntimeError):
        pass

    stub(f"{PACKAGE}.api", AqaraApi=object, AqaraAuthError=AqaraAuthError)
    stub(
        f"{PACKAGE}.device_info",
        build_child_device_info=lambda *args: {},
        build_device_info=lambda *args: {},
    )
    stub(f"{PACKAGE}.u200", U200_BINARY_SENSORS_DEF=[], U200_SENSORS_DEF=[])

    with patch.dict(sys.modules, stubs):
        for name in tuple(sys.modules):
            if name.startswith(f"{PACKAGE}.") and name not in stubs:
                sys.modules.pop(name)
        modules = (
            importlib.import_module(f"{PACKAGE}.bridge_specs"),
            importlib.import_module(f"{PACKAGE}.binary_sensor"),
            importlib.import_module(f"{PACKAGE}.push"),
            importlib.import_module(f"{PACKAGE}.sensor"),
            importlib.import_module(f"{PACKAGE}.event"),
            importlib.import_module(f"{PACKAGE}.binary_sensors"),
            importlib.import_module(f"{PACKAGE}.sensors"),
            importlib.import_module(f"{PACKAGE}.events"),
            importlib.import_module(f"{PACKAGE}.entity_migration"),
        )
    return modules


(
    bridge_specs,
    binary_sensor_module,
    push_module,
    sensor_module,
    event_module,
    binary_sensors,
    sensors,
    events,
    entity_migration,
) = _import_test_modules()


class _Coordinator:
    name = "g410-state"
    update_interval = None

    def __init__(self):
        self.data = {}
        self.updates = []
        self.refresh_requests = 0

    def async_set_updated_data(self, data):
        self.data = data
        self.updates.append(data)

    async def async_request_refresh(self):
        self.refresh_requests += 1


class _Hass:
    @staticmethod
    def async_create_task(coro):
        asyncio.run(coro)


def _manager(coordinator: _Coordinator, model: str = "lumi.camera.agl006"):
    manager = push_module.AqaraBridgePushManager.__new__(push_module.AqaraBridgePushManager)
    manager._event_id = 0
    manager._seen_event_ids = {}
    manager._cameras = {}
    manager._g2h_pro_cameras = {}
    manager._g410_doorbells = {"g410": {"did": "g410", "model": model}}
    manager._g4_doorbells = {}
    manager._hubs_m3 = {}
    manager._hubs_m100 = {}
    manager._hubs_m200 = {}
    manager._a100_pro_locks = {}
    manager._acn002_locks = {}
    manager._presence_devices = {}
    manager._g410_coordinators = {"g410": coordinator}
    manager._g410_state = {"g410": {}}
    return manager


class FP2CountingTests(unittest.TestCase):
    def test_counting_labels_preserve_entity_identity_and_measurement_type(self):
        expected = {
            "0.60.85": ("people_counting", "people_counting", "People Counting"),
            "0.61.85": (
                "people_counting_by_mins",
                "people_counting_per_minute",
                "Maximum People Count (1 min)",
            ),
            "13.120.85": (
                "all_zone_statistics",
                "whole_area_entries_30min",
                "Whole Area Entries (30 min)",
            ),
        }
        for resource_id, (key, translation_key, name) in expected.items():
            with self.subTest(resource_id=resource_id):
                spec = bridge_specs.FP2_GROUP_SPEC_MAPS["medium"][resource_id]
                sensor = sensor_module.AqaraFP2Sensor(
                    _Coordinator(), "fp2", "FP2", spec, "lumi.motion.agl001", "FP2"
                )
                self.assertEqual(f"fp2_fp2_sensor_{key}", sensor._attr_unique_id)
                self.assertEqual(translation_key, sensor._attr_translation_key)
                self.assertEqual(name, spec["name"])
                self.assertEqual("measurement", spec["state_class"])

    def test_translations_include_corrected_counting_labels(self):
        translations = ROOT / "custom_components" / "ha_aqara_devices" / "translations"
        for path in sorted(translations.glob("*.json")):
            with self.subTest(language=path.stem):
                sensors = json.loads(path.read_text())["entity"]["sensor"]
                self.assertTrue(sensors["people_counting_per_minute"]["name"])
                self.assertTrue(sensors["whole_area_entries_30min"]["name"])
                self.assertNotIn("whole_area_people_count_10s", sensors)
                # Aqara has not confirmed zone reporting behavior.
                self.assertIn("zone_people_count_10s", sensors)

    def test_counting_resources_are_subscribed_only_for_enabled_entities(self):
        for enabled_keys, expected_resources in (
            ([], []),
            (["people_counting_by_mins"], ["0.61.85"]),
            (["all_zone_statistics"], ["13.120.85"]),
            (["people_counting_by_mins", "all_zone_statistics"], ["0.61.85", "13.120.85"]),
        ):
            with self.subTest(enabled_keys=enabled_keys):
                subscriptions = bridge_specs.build_active_subscriptions(
                    enabled_unique_ids={f"fp2_fp2_sensor_{key}" for key in enabled_keys},
                    cameras=[],
                    g2h_pro_cameras=[],
                    g410_doorbells=[],
                    g4_doorbells=[],
                    hubs_m3=[],
                    hubs_m100=[],
                    hubs_m200=[],
                    a100_pro_locks=[],
                    acn002_locks=[],
                    presence_devices=[{"did": "fp2", "model": "lumi.motion.agl001"}],
                )
                self.assertEqual(
                    [{"subjectId": "fp2", "resourceIds": expected_resources}]
                    if expected_resources else [],
                    subscriptions,
                )

    def test_push_statistics_merge_with_existing_count_and_allow_decreases(self):
        coordinator = _Coordinator()
        coordinator.data = {"people_counting": 3.0}
        manager = _manager(_Coordinator())
        manager._presence_devices = {"fp2": {"model": "lumi.motion.agl001"}}
        manager._presence_coordinators = {"fp2": {"medium": coordinator}}
        manager._presence_state = {"fp2": {"medium": {}}}
        # The shared push router must not mistake this device for a hub child.
        manager._child_devices = {}
        manager._child_resource_specs = {}

        for payload_type in ("snapshot", "batch"):
            with self.subTest(payload_type=payload_type):
                for minute_maximum, entries in ((4, 7), (1, 0)):
                    manager._apply_events(payload_type, [
                        {"subjectId": "fp2", "resourceId": "0.61.85", "value": str(minute_maximum)},
                        {"subjectId": "fp2", "resourceId": "13.120.85", "value": str(entries)},
                    ])
                    self.assertEqual({
                        "people_counting": 3.0,
                        "people_counting_by_mins": float(minute_maximum),
                        "all_zone_statistics": entries,
                    }, coordinator.data)


class PushPollingTests(unittest.TestCase):
    def test_sse_only_keeps_polling_for_non_reportable_children(self):
        manager = push_module.AqaraBridgePushManager.__new__(push_module.AqaraBridgePushManager)
        standard = _Coordinator()
        polled_child = _Coordinator()
        pushed_child = _Coordinator()
        manager._camera_coordinators = {"standard": standard}
        manager._g2h_pro_coordinators = {}
        manager._g410_coordinators = {}
        manager._g4_coordinators = {}
        manager._m3_coordinators = {}
        manager._m100_coordinators = {}
        manager._m200_coordinators = {}
        manager._a100_pro_coordinators = {}
        manager._acn002_coordinators = {}
        manager._presence_coordinators = {}
        manager._child_coordinators = {
            "polled": polled_child,
            "pushed": pushed_child,
        }
        manager._child_polling_dids = {"polled"}
        manager._sse_connected = None
        manager._hass = _Hass()

        manager._set_sse_connected(True)

        self.assertIsNone(standard.update_interval)
        self.assertEqual(polled_child.update_interval.total_seconds(), 300)
        self.assertIsNone(pushed_child.update_interval)

        manager._set_sse_connected(False)

        self.assertEqual(standard.update_interval.total_seconds(), 300)
        self.assertEqual(pushed_child.update_interval.total_seconds(), 300)
        self.assertEqual(standard.refresh_requests, 1)
        self.assertEqual(pushed_child.refresh_requests, 1)

    def test_subscription_normalization_preserves_attach(self):
        subscriptions = push_module.AqaraBridgePushManager._normalize_subscriptions(
            [
                {
                    "subjectId": "child.did",
                    "resourceIds": ["3.1.85"],
                    "attach": "ha_aqara_devices",
                },
                {
                    "subjectId": "child.did",
                    "resourceIds": ["4.1.85"],
                },
            ]
        )

        self.assertEqual(
            subscriptions,
            [
                {
                    "subjectId": "child.did",
                    "resourceIds": ["3.1.85", "4.1.85"],
                    "attach": "ha_aqara_devices",
                }
            ],
        )

    def test_push_merges_into_latest_polled_coordinator_state(self):
        manager = push_module.AqaraBridgePushManager.__new__(push_module.AqaraBridgePushManager)
        coordinator = _Coordinator()
        coordinator.data = {"reported": "old", "polled": "current"}

        state = manager._base_state(
            "batch",
            ("device", "child.did", coordinator.name),
            {"reported": "old", "polled": "stale"},
            coordinator,
            {},
        )

        self.assertEqual(state, {"reported": "old", "polled": "current"})

    def test_push_preserves_cached_state_omitted_from_partial_poll(self):
        manager = push_module.AqaraBridgePushManager.__new__(push_module.AqaraBridgePushManager)
        coordinator = _Coordinator()
        coordinator.data = {"polled": "current"}

        state = manager._base_state(
            "batch",
            ("device", "child.did", coordinator.name),
            {"reported": "cached", "polled": "stale"},
            coordinator,
            {},
        )

        self.assertEqual(state, {"reported": "cached", "polled": "current"})


class PushLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_listener_shutdown_does_not_restart_polling(self):
        manager = push_module.AqaraBridgePushManager.__new__(push_module.AqaraBridgePushManager)
        manager._stop_event = asyncio.Event()
        manager._connected_event = asyncio.Event()
        manager._set_sse_connected = Mock()

        async def _stop_stream():
            manager._stop_event.set()

        manager._stream_events = _stop_stream

        await manager._listen_loop()

        manager._set_sse_connected.assert_not_called()


def _event(resource_id: str, value: str, **metadata):
    event = {
        "subjectId": "g410",
        "resourceId": resource_id,
        "value": value,
        "statusCode": 0,
    }
    event.update(metadata)
    return event


def _ring_entity(coordinator: _Coordinator, *, mock_schedule: bool = True):
    entity = binary_sensor_module.AqaraBinarySensor(
        coordinator,
        "g410",
        "Doorbell",
        None,
        binary_sensors.G410_DOORBELL_RING,
        "lumi.camera.agl006",
        "Aqara G410",
    )
    if mock_schedule:
        entity._schedule_event_clear = Mock()
    return entity


def _face_entity(coordinator: _Coordinator):
    return sensor_module.AqaraSensor(
        coordinator,
        "g410",
        "Doorbell",
        sensors.G410_FACE_RECOGNITION_EVENT,
        "lumi.camera.agl006",
        "Aqara G410",
    )


def _face_event_entity(coordinator: _Coordinator):
    return event_module.AqaraEvent(
        coordinator,
        "g410",
        "Doorbell",
        "lumi.camera.agl006",
        events.G410_FACE_RECOGNITION_EVENT,
        "Aqara G410",
    )


def _child_voltage_entity(coordinator: _Coordinator):
    return sensor_module.AqaraGenericChildSensor(
        coordinator,
        {
            "did": "smoke.did",
            "parent_did": "hub.did",
            "model": "lumi.sensor_smoke.acn03",
            "device_name": "Smoke detector",
            "resource_id": "8.0.2008",
            "unique_id": "smoke.did_child_8.0.2008",
            "name": "Battery voltage",
            "translation_key": "battery_voltage",
            "unit": "V",
            "value_type": "float",
            "scale": 0.001,
            "device_class": "voltage",
            "state_class": "measurement",
            "suggested_display_precision": 3,
        },
    )


class GenericChildSensorTests(unittest.TestCase):
    def test_battery_voltage_is_converted_to_volts(self):
        coordinator = _Coordinator()
        entity = _child_voltage_entity(coordinator)

        for raw in (2915, "2915"):
            with self.subTest(raw=raw):
                coordinator.data = {"8.0.2008": raw}
                self.assertEqual(entity.native_value, 2.915)

        self.assertEqual(entity._attr_native_unit_of_measurement, "V")
        self.assertEqual(entity._attr_device_class, "voltage")
        self.assertEqual(entity._attr_state_class, "measurement")
        self.assertEqual(entity._attr_suggested_display_precision, 3)

    def test_battery_voltage_handles_missing_and_invalid_values(self):
        coordinator = _Coordinator()
        entity = _child_voltage_entity(coordinator)

        self.assertIsNone(entity.native_value)

        coordinator.data = {"8.0.2008": "unknown"}
        self.assertIsNone(entity.native_value)


class LockDoorEventTests(unittest.TestCase):
    def setUp(self):
        self.coordinator = _Coordinator()
        self.manager = _manager(_Coordinator())
        self.lock = {"did": "lock", "model": "aqara.lock.agl002", "deviceName": "Front"}
        self.entity = self.setup_lock("a100_pro", self.lock)
        self.sensor = sensor_module.AqaraSensor(
            self.coordinator, "lock", "Front", sensors.A100_PRO_DOOR_EVENT,
            self.lock["model"], "Aqara A100",
        )

    def setup_lock(self, family, lock):
        did = lock["did"]
        coordinators = {did: self.coordinator}
        setattr(self.manager, f"_{family}_locks", {did: lock})
        setattr(self.manager, f"_{family}_coordinators", coordinators)
        setattr(self.manager, f"_{family}_state", {did: {}})
        data = {f"{family}_locks": [lock], f"{family}_coordinators": coordinators}
        hass = SimpleNamespace(data={event_module.DOMAIN: {"entry": data}})
        entities = []
        asyncio.run(event_module.async_setup_entry(hass, SimpleNamespace(entry_id="entry"), entities.extend))
        entity, = entities
        asyncio.run(entity.async_added_to_hass())
        return entity

    @staticmethod
    def report(value="4", msg_id="a", **fields):
        return {"subjectId": "lock", "resourceId": "13.17.85", "value": value,
                "msgId": msg_id, "time": 123, "statusCode": 0} | fields

    def test_same_batch_preserves_repeats_and_order_but_not_redelivery(self):
        reports = [
            self.report(), self.report(msg_id="b"), self.report(time=124),
            self.report("0"), self.report(),
        ]
        self.manager._apply_events("batch", reports)
        for update in self.coordinator.updates:
            self.coordinator.data = update
            self.entity._handle_coordinator_update()
            self.sensor._handle_coordinator_update()
        events = self.entity._triggered_events
        self.assertEqual([kind for kind, _ in events], ["attempted_break_in"] * 3 + ["door_opened"])
        self.assertEqual([data["time"] for _, data in events], [123, 123, 124, 123])
        self.assertEqual(len({data["event_id"] for _, data in events}), 4)
        self.assertEqual(self.sensor._attr_native_value, "door_opened")
        self.assertEqual(self.sensor._attr_unique_id, "lock_door_event")
        self.assertIsNone(self.sensor._event_token_key)

    def test_polling_snapshot_and_late_repeat_do_not_retrigger_or_revert_sensor(self):
        self.manager._apply_events("batch", [self.report()])
        self.entity._handle_coordinator_update()
        self.coordinator.async_set_updated_data({"door_event": 1})
        self.entity._handle_coordinator_update()
        self.sensor._handle_coordinator_update()
        self.manager._apply_events("snapshot", [self.report(msg_id="historical")])
        self.manager._apply_events("batch", [self.report()])
        self.assertEqual(self.coordinator.data, {"door_event": 1})
        self.assertEqual(self.sensor._attr_native_value, "door_closed")
        self.manager._apply_events("batch", [self.report("4", resourceId="13.88.85")])
        self.entity._handle_coordinator_update()
        self.assertEqual(len(self.entity._triggered_events), 1)
        self.manager._apply_events("batch", [self.report(msg_id="new")])
        self.entity._handle_coordinator_update()
        self.assertEqual(len(self.entity._triggered_events), 2)

    def test_multi_item_message_and_unidentified_reports(self):
        pair = [self.report(itemIndex=0), self.report(itemIndex=1)]
        self.manager._apply_events("batch", pair + pair)
        for _ in range(2):
            self.manager._apply_events("batch", [self.report(msg_id=None, time=None)])
        self.assertEqual(len(self.coordinator.updates), 4)
        self.assertNotIn("door_event__event_time", self.coordinator.data)

    def test_large_two_lock_batch_over_http(self):
        # Other test modules can leave a stub in place of the installed aiohttp.
        with patch.dict(sys.modules):
            if getattr(sys.modules.get("aiohttp"), "ClientSession", None) is object:
                sys.modules.pop("aiohttp")
            try:
                from aiohttp import ClientSession, ClientTimeout, web
                from aiohttp.test_utils import TestServer
            except ModuleNotFoundError:
                self.skipTest("HTTP transport test requires aiohttp")

            reports = [
                self.report(msg_id=str(i), subjectId=did, time=i + 1, attach="x" * 200)
                for i in range(256) for did in ("lock", "other")
            ]
            payload = json.dumps({"type": "batch", "events": reports})
            self.assertGreater(len(payload), 128 * 1024)

            async def stream(request):
                return web.Response(
                    text=f"event: batch\r\ndata: {payload}\r\n\r\nevent: heartbeat\n\n",
                    content_type="text/event-stream",
                )

            async def listen():
                app = web.Application()
                app.router.add_get("/events", stream)
                async with TestServer(app) as server, ClientSession() as session:
                    self.manager._bridge_url = str(server.make_url("/")).rstrip("/")
                    self.manager._bridge_token = "test"
                    self.manager._session = session
                    self.manager._connected_event = asyncio.Event()
                    self.manager._stop_event = asyncio.Event()
                    self.manager._set_sse_connected = Mock()
                    await self.manager._stream_events()

            other = _Coordinator()
            self.manager._a100_pro_locks["other"] = {"did": "other"}
            self.manager._a100_pro_coordinators["other"] = other
            with patch.object(push_module, "ClientTimeout", ClientTimeout):
                asyncio.run(listen())
            for coordinator in (self.coordinator, other):
                self.assertEqual([u["door_event__event_time"] for u in coordinator.updates], list(range(1, 257)))

    def test_chunked_sse_handles_split_utf8_and_bounds_multiline_events(self):
        async def chunks(size):
            for chunk in (b"data: \xc3", b"\xa9\r", b"\n\r\ndata: 2\n\n"):
                yield chunk

        async def read():
            return [line async for line in push_module._sse_lines(SimpleNamespace(iter_chunked=chunks))]

        with patch.object(push_module, "_MAX_SSE_EVENT_BYTES", 12):
            self.assertEqual(asyncio.run(read()), ["data: é", "", "data: 2", ""])
        with patch.object(push_module, "_MAX_SSE_EVENT_BYTES", 11):
            with self.assertRaisesRegex(ValueError, "size limit"):
                asyncio.run(read())

    def test_invalid_values_do_not_become_open_or_consume_an_id(self):
        for value in ("", None, "bad", -1, 6, 4.2, False):
            self.manager._apply_events("batch", [self.report(value)])
            self.assertIsNone(bridge_specs.coerce_spec_value(
                sensors.A100_PRO_DOOR_EVENT, value, apply_scale=True,
            ))
        self.manager._apply_events("batch", [self.report(statusCode=1)])
        self.assertEqual(self.coordinator.updates, [])
        self.manager._apply_events("batch", [self.report()])
        self.assertEqual(len(self.coordinator.updates), 1)

    def test_models_codes_and_independent_subscriptions(self):
        for family, model in (("a100_pro", "aqara.lock.agl002"), ("a100_pro", "aqara.lock.acn001"),
                              ("acn002", "aqara.lock.acn002")):
            lock = dict(self.lock, model=model, did=model)
            self.coordinator = _Coordinator()
            entity = self.setup_lock(family, lock)
            self.manager._apply_events("batch", [self.report(i, subjectId=model) for i in range(6)])
            for update in self.coordinator.updates:
                self.coordinator.data = update
                entity._handle_coordinator_update()
            self.assertEqual([kind for kind, _ in entity._triggered_events], entity._attr_event_types)
            sensor_id = f"{model}_door_event"
            event_id = entity._attr_unique_id
            self.assertNotEqual(sensor_id, event_id)
            for enabled in (set(), {event_id}, {sensor_id}, {sensor_id, event_id}):
                subscriptions = bridge_specs.build_active_subscriptions(
                    enabled, cameras=[], g2h_pro_cameras=[], g410_doorbells=[], g4_doorbells=[],
                    hubs_m3=[], hubs_m100=[], hubs_m200=[], presence_devices=[],
                    a100_pro_locks=[lock] if family == "a100_pro" else [],
                    acn002_locks=[lock] if family == "acn002" else [],
                )
                expected = [{"subjectId": model, "resourceIds": ["13.17.85"]}] if enabled else []
                self.assertEqual(subscriptions, expected)

    def test_event_translations_match_sensor_codes(self):
        translations = ROOT / "custom_components" / "ha_aqara_devices" / "translations"
        for path in translations.glob("*.json"):
            entities = json.loads(path.read_text())["entity"]
            door = entities["event"]["door_event"]
            self.assertEqual(door["state_attributes"]["event_type"]["state"],
                             entities["sensor"]["door_event"]["state"])


class G410EventTests(unittest.TestCase):
    def test_real_ring_activates_once_and_refresh_does_not_extend_it(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)
        entity = _ring_entity(coordinator, mock_schedule=False)
        entity.hass = object()
        clock = Mock(return_value=100.0)
        schedule = Mock(return_value=lambda: None)

        with (
            patch.object(binary_sensor_module.time, "time", clock),
            patch.object(binary_sensor_module, "async_call_later", schedule),
        ):
            manager._apply_events("batch", [_event("13.12.85", "1")])
            entity._handle_coordinator_update()
            self.assertTrue(entity.is_on)
            self.assertEqual(110.0, entity._event_active_until)

            clock.return_value = 105.0
            entity._handle_coordinator_update()
            self.assertEqual(110.0, entity._event_active_until)

            clock.return_value = 111.0
            self.assertFalse(entity.is_on)

        self.assertGreater(coordinator.data["bell_ring"], 0)
        schedule.assert_called_once()

    def test_face_after_old_ring_does_not_reactivate_ring(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)
        entity = _ring_entity(coordinator)
        manager._apply_events("batch", [_event("13.12.85", "1")])
        entity._handle_coordinator_update()

        manager._apply_events("batch", [_event("13.95.85", "member-7")])
        entity._handle_coordinator_update()

        entity._schedule_event_clear.assert_called_once_with()
        self.assertEqual("member-7", coordinator.data["detect_face_event"])

    def test_snapshot_with_historical_ring_is_ignored(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)

        manager._apply_events("snapshot", [_event("13.12.85", "1")])

        self.assertEqual([], coordinator.updates)
        self.assertNotIn("bell_ring", manager._g410_state["g410"])

    def test_two_ring_pushes_get_two_occurrence_ids(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)
        entity = _ring_entity(coordinator)

        manager._apply_events("batch", [_event("13.12.85", "1")])
        first_id = coordinator.data["bell_ring"]
        entity._handle_coordinator_update()
        manager._apply_events("batch", [_event("13.12.85", "1")])
        second_id = coordinator.data["bell_ring"]
        entity._handle_coordinator_update()

        self.assertNotEqual(first_id, second_id)
        self.assertEqual(2, entity._schedule_event_clear.call_count)

    def test_two_ring_events_in_one_batch_are_published_separately(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)

        manager._apply_events(
            "batch",
            [_event("13.12.85", "1"), _event("13.12.85", "1")],
        )

        self.assertEqual(2, len(coordinator.updates))
        self.assertNotEqual(
            coordinator.updates[0]["bell_ring"],
            coordinator.updates[1]["bell_ring"],
        )

    def test_two_identical_face_recognitions_are_both_represented(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)
        entity = _face_entity(coordinator)

        manager._apply_events("batch", [_event("13.95.85", "member-7")])
        entity._handle_coordinator_update()
        first_event_id = entity._attr_extra_state_attributes["event_id"]
        manager._apply_events("batch", [_event("13.95.85", "member-7")])
        entity._handle_coordinator_update()
        second_event_id = entity._attr_extra_state_attributes["event_id"]

        self.assertEqual("member-7", entity._attr_native_value)
        self.assertNotEqual(first_event_id, second_event_id)
        self.assertEqual(2, entity._write_count)

    def test_two_identical_face_recognitions_trigger_two_events(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)
        entity = _face_event_entity(coordinator)

        manager._apply_events(
            "batch",
            [_event("13.95.85", "member-7", msgId="first", time=1710000000000)],
        )
        entity._handle_coordinator_update()
        manager._apply_events(
            "batch",
            [_event("13.95.85", "member-7", msgId="second", time=1710000001000)],
        )
        entity._handle_coordinator_update()

        self.assertEqual(
            [
                ("recognized", {"member_id": "member-7", "time": 1710000000000}),
                ("recognized", {"member_id": "member-7", "time": 1710000001000}),
            ],
            entity._triggered_events,
        )

    def test_face_recognitions_without_msg_id_get_unique_events(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)
        entity = _face_event_entity(coordinator)

        for _ in range(2):
            manager._apply_events(
                "batch",
                [_event("13.95.85", "member-7", time=1710000000000)],
            )
            entity._handle_coordinator_update()

        self.assertEqual(2, len(entity._triggered_events))

    def test_different_members_without_msg_id_get_unique_events(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)
        entity = _face_event_entity(coordinator)

        for member_id in ("member-7", "member-8"):
            manager._apply_events(
                "batch",
                [_event("13.95.85", member_id, time=1710000000000)],
            )
            entity._handle_coordinator_update()

        self.assertEqual(
            ["member-7", "member-8"],
            [event_data["member_id"] for _, event_data in entity._triggered_events],
        )

    def test_replayed_msg_id_is_handled_once(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)
        entity = _face_event_entity(coordinator)
        payload = _event(
            "13.95.85",
            "member-7",
            msgId="same-message",
            time=1710000000000,
        )

        for _ in range(2):
            manager._apply_events("batch", [payload])
            entity._handle_coordinator_update()

        self.assertEqual(1, len(entity._triggered_events))

    def test_delayed_replayed_msg_id_is_handled_once(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)
        entity = _face_event_entity(coordinator)
        first = _event(
            "13.95.85",
            "member-7",
            msgId="first-message",
            time=1710000000000,
        )
        second = _event(
            "13.95.85",
            "member-8",
            msgId="second-message",
            time=1710000001000,
        )

        for payload in (first, second, first):
            manager._apply_events("batch", [payload])
            entity._handle_coordinator_update()

        self.assertEqual(
            ["member-7", "member-8"],
            [event_data["member_id"] for _, event_data in entity._triggered_events],
        )

    def test_face_event_without_time_does_not_reuse_previous_time(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)
        entity = _face_event_entity(coordinator)

        manager._apply_events(
            "batch",
            [_event("13.95.85", "member-7", msgId="first", time=1710000000000)],
        )
        entity._handle_coordinator_update()
        manager._apply_events(
            "batch",
            [_event("13.95.85", "member-7", msgId="second")],
        )
        entity._handle_coordinator_update()

        self.assertEqual(
            ("recognized", {"member_id": "member-7"}),
            entity._triggered_events[-1],
        )

    def test_known_g410_log_hashes_member_id(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)

        with self.assertLogs(push_module._LOGGER, level="DEBUG") as logs:
            manager._apply_events(
                "batch",
                [_event("13.95.85", "private-member-id", msgId="first", time=1710000000000)],
            )

        self.assertTrue(any("valueHash=" in line for line in logs.output))
        self.assertFalse(any("private-member-id" in line for line in logs.output))

    def test_event_resources_are_not_queryable(self):
        self.assertFalse(binary_sensors.G410_DOORBELL_RING["queryable"])
        self.assertFalse(sensors.G410_FACE_RECOGNITION_EVENT["queryable"])

    def test_g410_resources_are_filtered_by_model(self):
        acn017_resources = set(
            bridge_specs.g410_resource_spec_map_for_model("lumi.camera.acn017")
        )
        agl006_resources = set(
            bridge_specs.g410_resource_spec_map_for_model("lumi.camera.agl006")
        )

        common_resources = {
            "8.0.2001",
            "14.11.85",
            "4.67.85",
            "4.55.85",
            "14.1.85",
            "14.110.85",
            "13.95.85",
            "13.12.85",
            "14.1.111",
            "14.1.1000",
            "14.65.85",
            "4.8.85",
            "4.66.85",
            "4.54.85",
            "4.68.85",
        }
        agl006_only_resources = {
            "14.75.85",
        }
        acn017_only_resources = {
            "14.68.85",
            "14.125.85",
            "13.108.85",
            "8.0.2032",
            "4.154.85",
            "4.138.85",
        }

        self.assertEqual(common_resources | agl006_only_resources, agl006_resources)
        self.assertEqual(common_resources | acn017_only_resources, acn017_resources)

    def test_agl006_face_detection_switch_uses_documented_payload(self):
        specs = bridge_specs.g410_state_specs_for_model("lumi.camera.agl006")
        face_detection = next(
            spec for spec in specs if spec.get("inApp") == "face_detect_enable"
        )

        self.assertEqual("14.75.85", face_detection["api"])
        self.assertEqual({"14.75.85": 1}, face_detection["on_data"])
        self.assertEqual({"14.75.85": 0}, face_detection["off_data"])
        self.assertNotIn(
            "14.75.85",
            bridge_specs.g410_resource_spec_map_for_model("lumi.camera.acn017"),
        )

    def test_stranger_face_resource_is_subscribed_only_for_acn017(self):
        enabled_unique_ids = {"g410_detect_stranger_face_event"}
        acn017_subscriptions = bridge_specs.build_active_subscriptions(
            enabled_unique_ids=enabled_unique_ids,
            cameras=[],
            g2h_pro_cameras=[],
            g410_doorbells=[{"did": "g410", "model": "lumi.camera.acn017"}],
            g4_doorbells=[],
            hubs_m3=[],
            hubs_m100=[],
            hubs_m200=[],
            a100_pro_locks=[],
            acn002_locks=[],
            presence_devices=[],
        )
        agl006_subscriptions = bridge_specs.build_active_subscriptions(
            enabled_unique_ids=enabled_unique_ids,
            cameras=[],
            g2h_pro_cameras=[],
            g410_doorbells=[{"did": "g410", "model": "lumi.camera.agl006"}],
            g4_doorbells=[],
            hubs_m3=[],
            hubs_m100=[],
            hubs_m200=[],
            a100_pro_locks=[],
            acn002_locks=[],
            presence_devices=[],
        )
        g4_subscriptions = bridge_specs.build_active_subscriptions(
            enabled_unique_ids={"g4_detect_stranger_face_event"},
            cameras=[],
            g2h_pro_cameras=[],
            g410_doorbells=[],
            g4_doorbells=[{"did": "g4"}],
            hubs_m3=[],
            hubs_m100=[],
            hubs_m200=[],
            a100_pro_locks=[],
            acn002_locks=[],
            presence_devices=[],
        )

        self.assertIn("13.108.85", bridge_specs.G4_RESOURCE_SPEC_MAP)
        self.assertEqual(
            [{"subjectId": "g410", "resourceIds": ["13.108.85"]}],
            acn017_subscriptions,
        )
        self.assertEqual([], agl006_subscriptions)
        self.assertEqual(
            [{"subjectId": "g4", "resourceIds": ["13.108.85"]}],
            g4_subscriptions,
        )

    def test_registry_cleanup_keeps_acn017_and_removes_agl006_entity(self):
        registry = SimpleNamespace(async_remove=Mock())
        obsolete_keys = {
            "detect_stranger_face_event",
            "time_sleep_enable",
            "device_night_tip_light",
            "doorbell_push_enable",
            "doorbell_record_enable",
            "image_flip",
            "restart_device",
            "restart_coordinator",
        }
        entries = [
            SimpleNamespace(
                entity_id="sensor.acn017_stranger_face",
                unique_id="acn017_detect_stranger_face_event",
            ),
            SimpleNamespace(
                entity_id="sensor.g4_stranger_face",
                unique_id="g4_detect_stranger_face_event",
            ),
            *[
                SimpleNamespace(
                    entity_id=f"test.agl006_{key}",
                    unique_id=f"agl006_{key}",
                )
                for key in obsolete_keys
            ],
        ]

        with (
            patch.object(entity_migration.er, "async_get", return_value=registry),
            patch.object(
                entity_migration.er,
                "async_entries_for_config_entry",
                return_value=entries,
            ),
        ):
            entity_migration.remove_obsolete_g410_entities(
                object(),
                "entry-id",
                [
                    {"did": "acn017", "model": "lumi.camera.acn017"},
                    {"did": "agl006", "model": "lumi.camera.agl006"},
                ],
            )

        self.assertEqual(
            {f"test.agl006_{key}" for key in obsolete_keys},
            {call.args[0] for call in registry.async_remove.call_args_list},
        )

    def test_stranger_face_push_is_accepted_for_acn017(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator, "lumi.camera.acn017")

        manager._apply_events(
            "batch",
            [_event("13.108.85", "0", msgId="stranger", time=1710000000000)],
        )

        self.assertEqual("0", coordinator.data["detect_stranger_face_event"])
        self.assertEqual(1, len(coordinator.updates))

    def test_unknown_g410_resource_is_logged_without_state_update(self):
        coordinator = _Coordinator()
        manager = _manager(coordinator)

        with self.assertLogs(push_module._LOGGER, level="DEBUG") as logs:
            manager._apply_events("batch", [_event("13.108.85", "Lingerer")])

        self.assertEqual([], coordinator.updates)
        self.assertTrue(
            any(
                "subjectId=g410 resourceId=13.108.85 valueHash=" in line
                for line in logs.output
            )
        )
        self.assertFalse(any("Lingerer" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
