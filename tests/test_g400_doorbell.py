"""Aqara Doorbell Camera G400: button presses through trait push."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "custom_components.ha_aqara_devices"
LOGGER_NAME = "custom_components.ha_aqara_devices"

DID = "lumi1.54ef44aa0746"
MODEL = "lumi.camera.agl013"
PATH = "9.Doorbell.ButtonEvent"
NOW = 1_797_962_000.0  # a fixed "now", in seconds


class _EnumLikeMeta(type):
    def __getattr__(cls, name):
        return name.lower()


class _EnumLike(metaclass=_EnumLikeMeta):
    pass


class _Entity:
    async def async_added_to_hass(self):
        return None

    def async_on_remove(self, func):
        self._on_remove = getattr(self, "_on_remove", []) + [func]

    def async_write_ha_state(self):
        self._write_count = getattr(self, "_write_count", 0) + 1


class _EventEntity(_Entity):
    def _trigger_event(self, event_type, event_attributes=None):
        self._triggered_events = getattr(self, "_triggered_events", []) + [(event_type, event_attributes or {})]


class _CoordinatorEntity(_Entity):
    def __init__(self, coordinator):
        self.coordinator = coordinator


class AqaraAuthError(RuntimeError):
    pass


def _import_test_modules():
    stubs = {}

    def stub(name: str, **attributes):
        module = ModuleType(name)
        for key, value in attributes.items():
            setattr(module, key, value)
        stubs[name] = module
        return module

    custom_components = stub("custom_components")
    custom_components.__path__ = [str(ROOT / "custom_components")]
    package = stub(PACKAGE)
    package.__path__ = [str(ROOT / "custom_components" / "ha_aqara_devices")]

    stub("aiohttp", ClientSession=object, ClientTimeout=lambda **kwargs: kwargs)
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
    stub("homeassistant.components.event", EventDeviceClass=_EnumLike, EventEntity=_EventEntity)
    stub("homeassistant.config_entries", ConfigEntry=object)
    stub("homeassistant.const", PERCENTAGE="%", UnitOfTemperature=_EnumLike)
    stub("homeassistant.core", HomeAssistant=object, callback=lambda func: func)
    stub("homeassistant.helpers")
    stub(
        "homeassistant.helpers.update_coordinator",
        CoordinatorEntity=_CoordinatorEntity,
        DataUpdateCoordinator=object,
    )
    stub(f"{PACKAGE}.api", AqaraApi=object, AqaraAuthError=AqaraAuthError)
    stub(
        f"{PACKAGE}.device_info",
        build_child_device_info=lambda *args: {},
        build_device_info=lambda did, name, model, label: {"did": did, "name": f"{label} ({name})", "model": model},
    )
    stub(f"{PACKAGE}.u200", U200_BINARY_SENSORS_DEF=[], U200_SENSORS_DEF=[])

    with patch.dict(sys.modules, stubs):
        for name in tuple(sys.modules):
            if name.startswith(f"{PACKAGE}.") and name not in stubs:
                sys.modules.pop(name)
        return (
            importlib.import_module(f"{PACKAGE}.const"),
            importlib.import_module(f"{PACKAGE}.g400"),
            importlib.import_module(f"{PACKAGE}.push"),
            importlib.import_module(f"{PACKAGE}.event"),
        )


const, g400, push_module, event_module = _import_test_modules()


def _event(value=0, *, age=1.0, msg_id="m1", path=PATH, status=0, did=DID, msg_type="spec_report", **extra):
    payload = {
        "type": msg_type,
        "subjectId": did,
        "resourceId": path,
        "value": value,
        "time": int((NOW - age) * 1000),
        "statusCode": status,
        "msgId": msg_id,
    }
    payload.update(extra)
    return payload


class _Response:
    def __init__(self, status=200, payload=None, lines=()):
        self.status = status
        self._payload = payload
        self.content = _Lines(lines)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self._payload

    async def text(self):
        return json.dumps(self._payload)


class _Lines:
    def __init__(self, lines):
        self._lines = list(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._lines:
            raise StopAsyncIteration
        return self._lines.pop(0)


class _Session:
    def __init__(self, health, sse_lines=()):
        self.health = health
        self.sse_lines = sse_lines
        self.requests = []

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        if url.endswith("/health"):
            return _Response(payload=self.health)
        return _Response(lines=self.sse_lines)


class _Api:
    def __init__(self, subscribe_response=None, unsubscribe_response=None, subscribe_error=None):
        self.subscribe_response = {"code": 0, "requestId": "req-1"} if subscribe_response is None else subscribe_response
        self.unsubscribe_response = {"code": 0} if unsubscribe_response is None else unsubscribe_response
        self.subscribe_error = subscribe_error
        self.calls = []

    async def ensure_valid_access_token(self, *args):
        self.calls.append(("token",))

    async def subscribe_resources(self, subscriptions):
        self.calls.append(("subscribe_resources", subscriptions))
        return {"code": 0}

    async def subscribe_traits(self, subscriptions):
        self.calls.append(("subscribe_traits", subscriptions))
        if self.subscribe_error is not None:
            raise self.subscribe_error
        return self.subscribe_response

    async def unsubscribe_traits(self, subscriptions):
        self.calls.append(("unsubscribe_traits", subscriptions))
        return self.unsubscribe_response


class _Loop:
    """Stands in for the event loop's timers, so a test decides when they fire."""

    def __init__(self):
        self.timers = []

    def call_later(self, delay, callback):
        timer = SimpleNamespace(delay=delay, callback=callback, cancelled=False)
        timer.cancel = lambda: setattr(timer, "cancelled", True)
        self.timers.append(timer)
        return timer

    def pending(self):
        return [timer for timer in self.timers if not timer.cancelled]

    def fire(self):
        timers, self.timers = self.timers, []
        for timer in timers:
            if not timer.cancelled:
                timer.callback()


class _Hass:
    def __init__(self):
        self.background = []
        self.loop = _Loop()

    def async_create_background_task(self, coro, name):
        coro.close()
        self.background.append(name)
        return SimpleNamespace(done=lambda: False, cancel=lambda: None)

    def async_create_task(self, coro):
        coro.close()


HEALTH_BETA = {"status": "UP", "rocketmqStarted": True, "capabilities": ["resource_report", "spec_report"]}
HEALTH_STABLE = {"status": "UP", "rocketmqStarted": True}


def _manager(*, doorbells=None, api=None, session=None, hub=None, subscriptions=()):
    doorbells = [{"did": DID, "model": MODEL, "deviceName": "Front Door"}] if doorbells is None else doorbells
    hub = g400.G400PressHub() if hub is None else hub
    manager = push_module.AqaraBridgePushManager(
        _Hass(),
        session or _Session(HEALTH_BETA),
        api or _Api(),
        "http://bridge:8080/",
        "token",
        [], [], [], [], [], [], [], [], [], [], [],
        {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {},
        set(),
        list(subscriptions),
        g400_doorbells=doorbells,
        g400_press_hub=hub,
    )
    manager._g400_press_filter = g400.G400PressFilter(now=lambda: NOW)
    return manager, hub


def _listen(hub, did=DID):
    presses = []
    hub.add_listener(did, presses.append)
    return presses


class G400ConstantsTests(unittest.TestCase):
    def test_model_is_the_g400_and_no_other_family(self):
        self.assertEqual(const.G400_MODELS, {"lumi.camera.agl013"})
        for name in ("G410_MODELS", "G4_MODELS", "G3_MODELS", "G2H_PRO_MODELS"):
            self.assertFalse(const.G400_MODELS & getattr(const, name), name)

    def test_press_path_matches_aqaras_device_data(self):
        self.assertEqual(g400.G400_PRESS_CODE_PATH, "9.Doorbell.ButtonEvent")
        self.assertEqual(g400.G400_PRESS_TYPES, {0: "single", 1: "double"})


class G400SubscriptionTests(unittest.TestCase):
    def test_one_subscription_per_doorbell(self):
        subscriptions = g400.build_g400_trait_subscriptions(
            [{"did": DID, "model": MODEL}, {"did": " ", "model": MODEL}, {"model": MODEL}, {"did": "lumi1.b"}]
        )
        self.assertEqual(
            subscriptions,
            [
                {"deviceId": DID, "codePaths": ["9.Doorbell.ButtonEvent"], "attach": "ha_aqara_devices"},
                {"deviceId": "lumi1.b", "codePaths": ["9.Doorbell.ButtonEvent"], "attach": "ha_aqara_devices"},
            ],
        )

    def test_no_doorbell_means_no_subscription(self):
        self.assertEqual(g400.build_g400_trait_subscriptions([]), [])


class G400PressTypeTests(unittest.TestCase):
    def test_values(self):
        cases = {
            0: "single", 1: "double", "0": "single", "1": "double", 0.0: "single", 1.0: "double",
            " 1 ": "double", "Single press": "single", "Double press": "double",
            2: "unknown", "2": "unknown", None: "unknown", "": "unknown", "ring": "unknown",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(g400.g400_press_type(value), expected)

    def test_booleans_are_not_presses(self):
        self.assertEqual(g400.g400_press_type(True), "unknown")
        self.assertEqual(g400.g400_press_type(False), "unknown")


class G400PressFilterTests(unittest.TestCase):
    def setUp(self):
        self.filter = g400.G400PressFilter(now=lambda: NOW)

    def check(self, payload_type="batch", **kwargs):
        return self.filter.check(payload_type, _event(**kwargs))

    def test_fresh_press_rings(self):
        verdict, details = self.check(value=1, age=0.8)
        self.assertEqual(verdict, g400.VERDICT_PRESS)
        self.assertEqual(details["press"], "double")
        self.assertEqual(details["age"], 0.8)
        self.assertEqual(details["time"], int((NOW - 0.8) * 1000))

    def test_snapshot_never_rings(self):
        self.assertEqual(self.check("snapshot", age=0.5)[0], g400.VERDICT_SNAPSHOT)
        self.assertEqual(self.check("Snapshot ", age=0.5, msg_id="m2")[0], g400.VERDICT_SNAPSHOT)
        # ... and seeing it in a snapshot does not use up the real press.
        self.assertEqual(self.check("batch", age=0.5, msg_id="m3")[0], g400.VERDICT_PRESS)

    def test_other_traits_and_resources_never_ring(self):
        for path in ("9.Doorbell.Other", "13.12.85", "0.BasicInformation.Reachable", ""):
            with self.subTest(path=path):
                self.assertEqual(self.check(path=path)[0], g400.VERDICT_OTHER_TRAIT)

    def test_failed_report_never_rings(self):
        self.assertEqual(self.check(status=1)[0], g400.VERDICT_FAILED)
        self.assertEqual(self.check(status="oops", msg_id="m2")[0], g400.VERDICT_FAILED)

    def test_old_report_never_rings(self):
        self.assertEqual(self.check(age=121)[0], g400.VERDICT_STALE)
        self.assertEqual(self.check(age=86_400, msg_id="m2")[0], g400.VERDICT_STALE)
        self.assertEqual(self.check(age=119, msg_id="m3")[0], g400.VERDICT_PRESS)

    def test_clock_slightly_ahead_still_rings(self):
        self.assertEqual(self.check(age=-3)[0], g400.VERDICT_PRESS)

    def test_same_message_rings_once(self):
        self.assertEqual(self.check(msg_id="same")[0], g400.VERDICT_PRESS)
        self.assertEqual(self.check(msg_id="same")[0], g400.VERDICT_DUPLICATE)
        self.assertEqual(self.check(msg_id="same", age=30)[0], g400.VERDICT_DUPLICATE)

    def test_without_message_id_time_and_value_identify_the_press(self):
        self.assertEqual(self.check(msg_id="", age=2)[0], g400.VERDICT_PRESS)
        self.assertEqual(self.check(msg_id="", age=2)[0], g400.VERDICT_DUPLICATE)
        self.assertEqual(self.check(msg_id="", age=1)[0], g400.VERDICT_PRESS)
        self.assertEqual(self.check(msg_id="", age=1, value=1)[0], g400.VERDICT_PRESS)

    def test_two_presses_in_a_row_both_ring(self):
        self.assertEqual(self.check(msg_id="a", age=6)[0], g400.VERDICT_PRESS)
        self.assertEqual(self.check(msg_id="b", age=1)[0], g400.VERDICT_PRESS)

    def test_two_doorbells_do_not_share_message_ids(self):
        self.assertEqual(self.check(msg_id="x")[0], g400.VERDICT_PRESS)
        self.assertEqual(self.check(msg_id="x", did="lumi1.other")[0], g400.VERDICT_PRESS)

    def test_time_in_seconds_is_accepted(self):
        verdict, details = self.filter.check("batch", _event(time=int(NOW) - 4))
        self.assertEqual(verdict, g400.VERDICT_PRESS)
        self.assertEqual(details["age"], 4.0)

    def test_missing_time_still_rings(self):
        for index, bad_time in enumerate((None, "", "soon", 0)):
            with self.subTest(time=bad_time):
                verdict, details = self.filter.check("batch", _event(time=bad_time, msg_id=f"t{index}"))
                self.assertEqual(verdict, g400.VERDICT_PRESS)
                self.assertNotIn("age", details)

    def test_memory_of_seen_presses_is_bounded(self):
        for index in range(g400.G400_SEEN_PRESS_CACHE_SIZE + 40):
            self.assertEqual(self.check(msg_id=f"m{index}")[0], g400.VERDICT_PRESS)
        self.assertEqual(len(self.filter._seen), g400.G400_SEEN_PRESS_CACHE_SIZE)
        self.assertEqual(self.check(msg_id=f"m{g400.G400_SEEN_PRESS_CACHE_SIZE + 39}")[0], g400.VERDICT_DUPLICATE)


class G400PressHubTests(unittest.TestCase):
    def test_listeners_get_their_own_doorbell_only(self):
        hub = g400.G400PressHub()
        front, back = _listen(hub, "front"), _listen(hub, "back")
        self.assertEqual(hub.fire("front", {"press_type": "single"}), 1)
        self.assertEqual(front, [{"press_type": "single"}])
        self.assertEqual(back, [])
        self.assertEqual(hub.fire("nobody", {}), 0)

    def test_removed_listener_is_not_called(self):
        hub = g400.G400PressHub()
        presses = []
        remove = hub.add_listener("front", presses.append)
        remove()
        remove()
        self.assertEqual(hub.fire("front", {}), 0)
        self.assertEqual(presses, [])

    def test_failing_listener_does_not_stop_the_next(self):
        hub = g400.G400PressHub()
        presses = []

        def broken(press):
            raise RuntimeError("boom")

        hub.add_listener("front", broken)
        hub.add_listener("front", presses.append)
        with self.assertLogs(LOGGER_NAME, logging.ERROR):
            self.assertEqual(hub.fire("front", {"press_type": "double"}), 2)
        self.assertEqual(presses, [{"press_type": "double"}])

    def test_listener_cannot_change_what_the_next_one_sees(self):
        hub = g400.G400PressHub()
        hub.add_listener("front", lambda press: press.clear())
        presses = _listen(hub, "front")
        hub.fire("front", {"press_type": "single"})
        self.assertEqual(presses, [{"press_type": "single"}])


def _model_answer(subscribable=True, with_press=True):
    traits = [{"traitId": 1, "traitCode": "Reachable", "parameter": {"readable": True, "writable": False, "subscribable": True}}]
    functions = [{"functionId": 1, "functionCode": "BasicInformation", "traits": traits}]
    endpoints = [{"endpointId": 0, "deviceType": 1, "functions": functions}]
    if with_press:
        endpoints.append(
            {
                "endpointId": 9,
                "deviceType": 2,
                "functions": [
                    {
                        "functionId": 2,
                        "functionCode": "Doorbell",
                        "traits": [
                            {
                                "traitId": 3,
                                "traitCode": "ButtonEvent",
                                "parameter": {"readable": False, "writable": False, "subscribable": subscribable},
                            }
                        ],
                    }
                ],
            }
        )
    return {"model": MODEL, "deviceTypesList": [], "endpoints": endpoints}


class G400TraitModelTests(unittest.IsolatedAsyncioTestCase):
    def test_reads_every_answer_shape(self):
        entry = _model_answer()
        shapes = {
            "map under result.data": {"code": 0, "result": {"data": {MODEL: entry}}},
            "map under result": {"code": 0, "result": {MODEL: entry}},
            "list under result.data": {"code": 0, "result": {"data": [entry]}},
            "list under result": {"code": 0, "result": [entry]},
            "single entry": {"code": 0, "result": entry},
        }
        for name, response in shapes.items():
            with self.subTest(shape=name):
                traits = g400.g400_model_traits(response, MODEL)
                self.assertEqual(
                    traits,
                    [
                        {"path": "0.BasicInformation.Reachable", "readable": True, "writable": False, "subscribable": True},
                        {"path": "9.Doorbell.ButtonEvent", "readable": False, "writable": False, "subscribable": True},
                    ],
                )

    def test_unusable_answers_give_no_traits(self):
        for response in (None, "nope", {}, {"result": None}, {"result": {"data": {}}}, {"result": {"data": {"other": {}}}},
                         {"result": {"data": {MODEL: {"endpoints": "x"}}}}, {"result": {"data": {MODEL: {"endpoints": [None, {"functions": [7]}]}}}}):
            with self.subTest(response=response):
                self.assertEqual(g400.g400_model_traits(response, MODEL), [])

    async def test_logs_whether_the_press_can_be_subscribed(self):
        api = SimpleNamespace(calls=[])

        async def query(models):
            api.calls.append(models)
            return {"code": 0, "result": {"data": {MODEL: _model_answer()}}}

        api.query_qlink_model_config = query
        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            await g400.async_log_g400_trait_model(api, {MODEL})
        self.assertEqual(api.calls, [[MODEL]])
        self.assertIn("press trait 9.Doorbell.ButtonEvent: readable=False writable=False subscribable=True", logs.output[0])

    async def test_says_so_when_the_press_trait_is_missing(self):
        async def query(models):
            return {"code": 0, "result": {"data": {MODEL: _model_answer(with_press=False)}}}

        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            await g400.async_log_g400_trait_model(SimpleNamespace(query_qlink_model_config=query), {MODEL})
        self.assertIn("press trait 9.Doorbell.ButtonEvent: not listed", logs.output[0])

    async def test_never_raises(self):
        async def refused(models):
            return {"code": 302, "message": "Missing parameters"}

        async def empty(models):
            return {"code": 0, "result": {"data": {}}}

        async def broken(models):
            raise RuntimeError("network down")

        async def junk(models):
            return "<html>"

        for query, expected in ((refused, "code=302"), (empty, "lists no traits"), (broken, "network down"), (junk, "refused")):
            with self.subTest(query=query.__name__):
                with self.assertLogs(LOGGER_NAME, logging.WARNING) as logs:
                    await g400.async_log_g400_trait_model(SimpleNamespace(query_qlink_model_config=query), {MODEL})
                self.assertIn(expected, logs.output[0])

    async def test_gives_up_on_a_slow_answer(self):
        async def slow(models):
            await asyncio.sleep(30)

        with patch.object(g400, "G400_TRAIT_MODEL_TIMEOUT_SECONDS", 0.01):
            with self.assertLogs(LOGGER_NAME, logging.WARNING) as logs:
                await g400.async_log_g400_trait_model(SimpleNamespace(query_qlink_model_config=slow), {MODEL})
        self.assertIn("could not read the trait list", logs.output[0])


class G400PushMessageTests(unittest.TestCase):
    def test_press_reaches_the_listener(self):
        manager, hub = _manager()
        presses = _listen(hub)
        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            manager._apply_events("batch", [_event(value=1, age=0.7)])
        self.assertEqual(presses, [{"press_type": "double", "time": int((NOW - 0.7) * 1000)}])
        self.assertIn("verdict=press", logs.output[0])
        self.assertIn("path=9.Doorbell.ButtonEvent", logs.output[0])
        self.assertIn("age=0.7", logs.output[0])

    def test_replays_and_other_reports_are_logged_but_do_not_ring(self):
        manager, hub = _manager()
        presses = _listen(hub)
        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            manager._apply_events("snapshot", [_event(age=3)])
            manager._apply_events("batch", [_event(age=500, msg_id="old")])
            manager._apply_events("batch", [_event(status=5, msg_id="bad")])
            manager._apply_events("batch", [_event(path="13.12.85", msg_type="resource_report", msg_id="res")])
        self.assertEqual(presses, [])
        self.assertEqual(
            [line.split("verdict=")[1].split(" ")[0] for line in logs.output],
            ["snapshot", "stale", "failed", "other_trait"],
        )

    def test_same_press_delivered_twice_rings_once(self):
        manager, hub = _manager()
        presses = _listen(hub)
        with self.assertLogs(LOGGER_NAME, logging.INFO):
            manager._apply_events("batch", [_event(msg_id="dup"), _event(msg_id="dup")])
            manager._apply_events("batch", [_event(msg_id="dup")])
        self.assertEqual(len(presses), 1)

    def test_press_with_no_entity_listening_is_reported(self):
        manager, _hub = _manager()
        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            manager._apply_events("batch", [_event()])
        self.assertTrue(any("had no listener" in line for line in logs.output))

    def test_other_devices_are_not_touched(self):
        manager, hub = _manager()
        presses = _listen(hub)
        manager._apply_events("batch", [_event(did="lumi1.someone_else"), {"type": "spec_report"}, "junk", None])
        self.assertEqual(presses, [])

    def test_manager_without_a_g400_ignores_g400_reports(self):
        manager, hub = _manager(doorbells=[])
        presses = _listen(hub)
        manager._apply_events("batch", [_event()])
        self.assertEqual(presses, [])
        self.assertEqual(manager._trait_subscriptions, [])


def _raw_event(message, *, did="unknown", label="some_event", msg_id="raw-1"):
    """A bridge event of type raw_message, as the bridge builds it around a message it cannot parse."""
    return {
        "type": "raw_message",
        "subjectId": did,
        "resourceId": f"raw_message.{label}",
        "value": message,
        "time": int((NOW - 1) * 1000),
        "statusCode": 0,
        "triggerSource": None,
        "attach": None,
        "msgId": msg_id,
        "openId": "open-1",
    }


def _press_message(value=0, *, age=0.8, msg_id="raw-1", did=DID, **item):
    data_item = {
        "deviceId": did,
        "endpointId": 9,
        "functionCode": "Doorbell",
        "traitCode": "ButtonEvent",
        "value": value,
        "time": int((NOW - age) * 1000),
        "statusCode": 0,
    }
    data_item.update(item)
    return {"openId": "open-1", "time": str(int(NOW * 1000)), "eventType": "some_event", "msgId": msg_id, "data": [data_item]}


class G400RawMessageTests(unittest.TestCase):
    def reports(self, message, dids=frozenset({DID})):
        return g400.g400_reports_from_raw_message(message, set(dids))

    def test_trait_shaped_item_becomes_a_report(self):
        self.assertEqual(
            self.reports(_press_message(1, age=2)),
            [
                {
                    "type": "raw_message",
                    "subjectId": DID,
                    "resourceId": "9.Doorbell.ButtonEvent",
                    "value": 1,
                    "time": int((NOW - 2) * 1000),
                    "statusCode": 0,
                    "msgId": "raw-1",
                }
            ],
        )

    def test_every_spelling_of_the_path_is_read(self):
        base = {"deviceId": DID, "value": 0}
        cases = {
            "endpoint as text": ({**base, "endpointId": "9", "functionCode": "Doorbell", "traitCode": "ButtonEvent"}, "9.Doorbell.ButtonEvent"),
            "endpoint zero": ({**base, "endpointId": 0, "functionCode": "BasicInformation", "traitCode": "Reachable"}, "0.BasicInformation.Reachable"),
            "codePath": ({**base, "codePath": "9.Doorbell.ButtonEvent"}, "9.Doorbell.ButtonEvent"),
            "resourceId": ({**base, "resourceId": "13.12.85"}, "13.12.85"),
        }
        for name, (item, path) in cases.items():
            with self.subTest(spelling=name):
                reports = self.reports({"eventType": "x", "msgId": "m", "data": [item]})
                self.assertEqual([report["resourceId"] for report in reports], [path])

    def test_every_place_the_device_id_can_sit_is_read(self):
        trait = {"endpointId": 9, "functionCode": "Doorbell", "traitCode": "ButtonEvent", "value": 0}
        messages = {
            "item deviceId": {"data": [{**trait, "deviceId": DID}]},
            "item did": {"data": [{**trait, "did": DID}]},
            "item subjectId": {"data": [{**trait, "subjectId": DID}]},
            "message deviceId": {"deviceId": DID, "data": [trait]},
            "message did, data as one object": {"did": DID, "data": trait},
            "no data, everything at the top": {**trait, "deviceId": DID},
        }
        for name, message in messages.items():
            with self.subTest(place=name):
                self.assertEqual([report["subjectId"] for report in self.reports(message)], [DID])

    def test_item_time_wins_and_message_time_is_the_fallback(self):
        with_item_time = _press_message(age=3)
        self.assertEqual(self.reports(with_item_time)[0]["time"], int((NOW - 3) * 1000))
        for missing in (None, ""):
            without = _press_message(time=missing)
            self.assertEqual(self.reports(without)[0]["time"], str(int(NOW * 1000)))

    def test_other_devices_and_shapeless_messages_give_nothing(self):
        for message in (
            _press_message(did="lumi1.someone_else"),
            {"eventType": "gateway_online", "data": {"did": DID, "time": "1"}},
            {"eventType": "x", "data": [{"deviceId": DID, "endpointId": True, "functionCode": "Doorbell", "traitCode": "ButtonEvent"}]},
            {"eventType": "x", "data": ["text", 7, None]},
            {"eventType": "x", "data": "text"},
            {},
            None,
            "text",
            [1, 2],
        ):
            with self.subTest(message=message):
                self.assertEqual(self.reports(message), [])

    def test_several_items_give_several_reports(self):
        message = _press_message()
        message["data"].append({"deviceId": DID, "endpointId": 9, "functionCode": "Doorbell", "traitCode": "Volume", "value": 3})
        message["data"].append({"deviceId": "lumi1.other", "endpointId": 9, "functionCode": "Doorbell", "traitCode": "ButtonEvent", "value": 0})
        self.assertEqual(
            [report["resourceId"] for report in self.reports(message)],
            ["9.Doorbell.ButtonEvent", "9.Doorbell.Volume"],
        )

    def test_log_text_hides_the_account_id_and_is_capped(self):
        text = g400.describe_raw_message(_press_message())
        self.assertIn("'openId': '<hidden>'", text)
        self.assertNotIn("open-1", text)
        self.assertIn("'traitCode': 'ButtonEvent'", text)
        long_text = g400.describe_raw_message({"data": "x" * 5000})
        self.assertLess(len(long_text), g400.RAW_MESSAGE_LOG_LIMIT + 60)
        self.assertIn("more characters", long_text)
        self.assertEqual(g400.describe_raw_message(None), "None")


class G400RawMessagePushTests(unittest.IsolatedAsyncioTestCase):
    def test_press_inside_a_raw_message_rings(self):
        manager, hub = _manager()
        presses = _listen(hub)
        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            manager._apply_events("batch", [_raw_event(_press_message(1, age=0.6))])
        self.assertEqual(presses, [{"press_type": "double", "time": int((NOW - 0.6) * 1000)}])
        self.assertIn("Aqara raw message from bridge: payloadType=batch label=raw_message.some_event g400_reports=1", logs.output[0])
        self.assertIn("'traitCode': 'ButtonEvent'", logs.output[0])
        self.assertNotIn("open-1", logs.output[0])
        self.assertIn("verdict=press", logs.output[1])

    def test_device_id_on_the_bridge_event_is_not_needed(self):
        for did in ("unknown", DID, ""):
            with self.subTest(bridge_subject=did):
                manager, hub = _manager()
                presses = _listen(hub)
                with self.assertLogs(LOGGER_NAME, logging.INFO):
                    manager._apply_events("batch", [_raw_event(_press_message(), did=did)])
                self.assertEqual(len(presses), 1)

    def test_replayed_old_failed_and_repeated_raw_presses_do_not_ring(self):
        manager, hub = _manager()
        presses = _listen(hub)
        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            manager._apply_events("snapshot", [_raw_event(_press_message(msg_id="a"))])
            manager._apply_events("batch", [_raw_event(_press_message(age=900, msg_id="b"))])
            manager._apply_events("batch", [_raw_event(_press_message(statusCode=7, msg_id="c"))])
            manager._apply_events("batch", [_raw_event(_press_message(msg_id="d"))])
            manager._apply_events("batch", [_raw_event(_press_message(msg_id="d"))])
        self.assertEqual(len(presses), 1)
        verdicts = [line.split("verdict=")[1].split(" ")[0] for line in logs.output if "verdict=" in line]
        self.assertEqual(verdicts, ["snapshot", "stale", "failed", "press", "duplicate"])

    def test_raw_message_that_is_not_a_press_is_logged_whole_and_does_not_ring(self):
        manager, hub = _manager()
        presses = _listen(hub)
        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            manager._apply_events("batch", [_raw_event({"eventType": "mystery", "openId": "open-1", "data": {"did": DID, "what": [1, 2]}})])
            manager._apply_events("batch", [_raw_event(_press_message(traitCode="Volume", value=4))])
        self.assertEqual(presses, [])
        self.assertIn("g400_reports=0 message={'eventType': 'mystery', 'openId': '<hidden>', 'data': {'did': '%s', 'what': [1, 2]}}" % DID, logs.output[0])
        self.assertIn("g400_reports=1", logs.output[1])
        self.assertIn("verdict=other_trait", logs.output[2])

    def test_raw_messages_about_other_devices_do_not_ring(self):
        manager, hub = _manager()
        presses = _listen(hub)
        with self.assertLogs(LOGGER_NAME, logging.INFO):
            manager._apply_events("batch", [_raw_event(_press_message(did="lumi1.other"), did="lumi1.other")])
        self.assertEqual(presses, [])

    def test_without_a_g400_raw_messages_are_left_alone(self):
        manager, hub = _manager(doorbells=[])
        presses = _listen(hub)
        with self.assertNoLogs(LOGGER_NAME, logging.INFO):
            manager._apply_events("batch", [_raw_event(_press_message())])
            manager._apply_events("batch", [_raw_event("not even a dict")])
        self.assertEqual(presses, [])

    def test_malformed_raw_values_never_break_the_stream(self):
        manager, hub = _manager()
        presses = _listen(hub)
        with self.assertLogs(LOGGER_NAME, logging.INFO):
            for value in (None, "text", 5, [1], {"data": None}, {"data": [{"deviceId": DID}]}):
                manager._apply_events("batch", [_raw_event(value)])
        self.assertEqual(presses, [])

    async def test_raw_press_reaches_the_doorbell_entity(self):
        manager, hub = _manager()
        entity = event_module.AqaraG400DoorbellEvent(hub, DID, "Front Door", MODEL)
        await entity.async_added_to_hass()
        with self.assertLogs(LOGGER_NAME, logging.INFO):
            manager._apply_events("snapshot", [_raw_event(_press_message(msg_id="before", age=40))])
            manager._apply_events("batch", [_raw_event(_press_message(0, age=1.5, msg_id="press"))])
        self.assertEqual(entity._triggered_events, [("ring", {"press_type": "single", "time": int((NOW - 1.5) * 1000)})])


def _sse(event_name, payload):
    return [f"event: {event_name}\n".encode(), f"data: {json.dumps(payload)}\n".encode(), b"\n"]


class G400PushStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_stream_snapshot_then_press(self):
        lines = (
            _sse("snapshot", {"type": "snapshot", "cursor": 4, "events": [_event(age=40, msg_id="earlier")]})
            + [b": keepalive\n", b"event: heartbeat\n", b"\n"]
            + _sse("batch", {"type": "batch", "cursor": 5, "events": [_event(value=0, age=0.9, msg_id="now")]})
        )
        session = _Session(HEALTH_BETA, lines)
        manager, hub = _manager(session=session)
        presses = _listen(hub)
        with self.assertLogs(LOGGER_NAME, logging.INFO):
            await manager._stream_events()
        self.assertEqual(presses, [{"press_type": "single", "time": int((NOW - 0.9) * 1000)}])
        url, kwargs = session.requests[0]
        self.assertEqual(url, "http://bridge:8080/events")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer token")

    async def test_start_with_only_a_g400_subscribes_and_listens(self):
        api = _Api()
        manager, _hub = _manager(api=api)
        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            await manager.async_start()
        self.assertEqual(
            api.calls,
            [
                ("token",),
                (
                    "subscribe_traits",
                    [{"deviceId": DID, "codePaths": ["9.Doorbell.ButtonEvent"], "attach": "ha_aqara_devices"}],
                ),
            ],
        )
        self.assertTrue(manager._traits_subscribed)
        self.assertTrue(manager._bridge_supports_traits)
        self.assertEqual(manager._hass.background, ["Aqara bridge SSE listener", "Aqara G400 press path monitor"])
        self.assertTrue(any("Subscribed Aqara traits for 1 G400 doorbell(s), 1 trait(s)" in line for line in logs.output))
        self.assertFalse(any("does not advertise" in line for line in logs.output))

    async def test_start_without_devices_still_skips_the_bridge(self):
        api = _Api()
        manager, _hub = _manager(api=api, doorbells=[])
        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            await manager.async_start()
        self.assertEqual(api.calls, [])
        self.assertEqual(manager._hass.background, [])
        self.assertTrue(any("skipping SSE startup" in line for line in logs.output))

    async def test_resource_subscriptions_still_happen_alongside(self):
        api = _Api()
        manager, _hub = _manager(api=api, subscriptions=[{"subjectId": "lumi1.g410", "resourceIds": ["13.12.85"]}])
        with self.assertLogs(LOGGER_NAME, logging.INFO):
            await manager.async_start()
        self.assertEqual([call[0] for call in api.calls], ["token", "subscribe_resources", "subscribe_traits"])

    async def test_stable_bridge_is_called_out(self):
        api = _Api()
        manager, _hub = _manager(api=api, session=_Session(HEALTH_STABLE))
        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            await manager.async_start()
        self.assertFalse(manager._bridge_supports_traits)
        self.assertTrue(any("does not advertise spec_report support" in line for line in logs.output))
        self.assertTrue(manager._traits_subscribed)

    async def test_refused_subscription_is_reported_and_start_continues(self):
        for response in ({"code": 304, "message": "Device permission denied", "msgDetails": "x"}, "<html>", None, {}):
            with self.subTest(response=response):
                api = _Api()
                api.subscribe_response = response
                manager, _hub = _manager(api=api)
                with self.assertLogs(LOGGER_NAME, logging.ERROR) as logs:
                    await manager.async_start()
                self.assertFalse(manager._traits_subscribed)
                self.assertTrue(manager._started)
                self.assertEqual(manager._hass.background, ["Aqara bridge SSE listener", "Aqara G400 press path monitor"])
                self.assertIn("Aqara refused the G400 trait subscription", logs.output[0])

    async def test_refusal_log_carries_aqaras_code_and_message(self):
        api = _Api(subscribe_response={"code": 304, "message": "Device permission denied", "msgDetails": "did"})
        manager, _hub = _manager(api=api)
        with self.assertLogs(LOGGER_NAME, logging.ERROR) as logs:
            await manager.async_start()
        self.assertIn("code=304 message=Device permission denied details=did", logs.output[0])

    async def test_network_error_while_subscribing_is_reported_and_start_continues(self):
        api = _Api(subscribe_error=RuntimeError("timeout"))
        manager, _hub = _manager(api=api)
        with self.assertLogs(LOGGER_NAME, logging.ERROR) as logs:
            await manager.async_start()
        self.assertIn("Aqara G400 trait subscription failed: timeout", logs.output[0])
        self.assertTrue(manager._started)
        self.assertFalse(manager._traits_subscribed)

    async def test_sign_in_failure_while_subscribing_is_not_hidden(self):
        manager, _hub = _manager(api=_Api(subscribe_error=AqaraAuthError("expired")))
        with self.assertRaises(AqaraAuthError):
            with self.assertLogs(LOGGER_NAME, logging.INFO):
                await manager.async_start()

    async def test_stop_unsubscribes(self):
        api = _Api()
        manager, _hub = _manager(api=api)
        with self.assertLogs(LOGGER_NAME, logging.INFO):
            await manager.async_start()
            manager._listen_task = None
            await manager.async_stop()
        self.assertEqual(
            api.calls[-1],
            ("unsubscribe_traits", [{"deviceId": DID, "codePaths": ["9.Doorbell.ButtonEvent"]}]),
        )
        self.assertFalse(manager._traits_subscribed)

    async def test_stop_survives_a_refused_unsubscribe(self):
        api = _Api(unsubscribe_response={"code": 500})
        manager, _hub = _manager(api=api)
        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            await manager.async_start()
            manager._listen_task = None
            await manager.async_stop()
        self.assertTrue(any("Aqara trait unsubscribe failed during shutdown" in line for line in logs.output))
        self.assertFalse(manager._traits_subscribed)

    async def test_stop_does_not_unsubscribe_what_was_never_subscribed(self):
        api = _Api(subscribe_response={"code": 304})
        manager, _hub = _manager(api=api)
        with self.assertLogs(LOGGER_NAME, logging.INFO):
            await manager.async_start()
            manager._listen_task = None
            await manager.async_stop()
        self.assertNotIn("unsubscribe_traits", [call[0] for call in api.calls])


class G400EventEntityTests(unittest.IsolatedAsyncioTestCase):
    def _entity(self, hub=None):
        hub = g400.G400PressHub() if hub is None else hub
        return hub, event_module.AqaraG400DoorbellEvent(hub, DID, "Front Door", MODEL)

    def test_is_a_doorbell_that_fires_ring(self):
        _hub, entity = self._entity()
        self.assertEqual(entity._attr_device_class, "doorbell")
        self.assertEqual(entity._attr_event_types, ["ring"])
        self.assertEqual(entity._attr_translation_key, "g400_doorbell")
        self.assertEqual(entity._attr_unique_id, f"{DID}_g400_doorbell")
        self.assertTrue(entity._attr_has_entity_name)
        self.assertFalse(entity._attr_should_poll)
        self.assertEqual(entity.device_info, {"did": DID, "name": "Aqara Doorbell G400 (Front Door)", "model": MODEL})

    def test_every_language_file_names_the_entity(self):
        translations = ROOT / "custom_components" / "ha_aqara_devices" / "translations"
        paths = sorted(translations.glob("*.json"))
        self.assertGreaterEqual(len(paths), 11)
        for path in paths:
            with self.subTest(language=path.stem):
                name = json.loads(path.read_text())["entity"]["event"]["g400_doorbell"]["name"]
                self.assertTrue(name.strip())
        english = json.loads((translations / "en.json").read_text())
        self.assertEqual(english["entity"]["event"]["g400_doorbell"]["name"], "Doorbell")

    async def test_press_fires_ring_with_the_press_type(self):
        hub, entity = self._entity()
        await entity.async_added_to_hass()
        hub.fire(DID, {"press_type": "double", "time": 1_797_961_999_200})
        hub.fire(DID, {"press_type": "single", "time": None})
        self.assertEqual(
            entity._triggered_events,
            [("ring", {"press_type": "double", "time": 1_797_961_999_200}), ("ring", {"press_type": "single"})],
        )
        self.assertEqual(entity._write_count, 2)

    async def test_nothing_fires_before_the_entity_is_added_or_after_it_is_removed(self):
        hub, entity = self._entity()
        hub.fire(DID, {"press_type": "single"})
        self.assertFalse(hasattr(entity, "_triggered_events"))
        await entity.async_added_to_hass()
        for remove in entity._on_remove:
            remove()
        hub.fire(DID, {"press_type": "single"})
        self.assertFalse(hasattr(entity, "_triggered_events"))

    async def test_platform_adds_one_entity_per_g400(self):
        hub = g400.G400PressHub()
        data = {
            "g410_coordinators": {},
            "g410_doorbells": [],
            "g400_doorbells": [{"did": DID, "model": MODEL, "deviceName": "Front Door"}, {"did": "lumi1.b", "model": MODEL}],
            "g400_press_hub": hub,
        }
        hass = SimpleNamespace(data={const.DOMAIN: {"entry": data}})
        added = []
        await event_module.async_setup_entry(hass, SimpleNamespace(entry_id="entry"), added.extend)
        self.assertEqual([entity._attr_unique_id for entity in added], [f"{DID}_g400_doorbell", "lumi1.b_g400_doorbell"])
        self.assertEqual(added[1]._device_name, "lumi1.b")

    async def test_platform_adds_nothing_without_a_g400(self):
        hass = SimpleNamespace(data={const.DOMAIN: {"entry": {"g400_press_hub": g400.G400PressHub()}}})
        added = []
        await event_module.async_setup_entry(hass, SimpleNamespace(entry_id="entry"), added.extend)
        self.assertEqual(added, [])

    async def test_end_to_end_bridge_report_to_ring(self):
        manager, hub = _manager()
        _hub, entity = self._entity(hub)
        await entity.async_added_to_hass()
        with self.assertLogs(LOGGER_NAME, logging.INFO):
            manager._apply_events("snapshot", [_event(age=30, msg_id="before")])
            manager._apply_events("batch", [_event(value=0, age=1.2, msg_id="press")])
            manager._apply_events("batch", [_event(value=0, age=1.2, msg_id="press")])
        self.assertEqual(entity._triggered_events, [("ring", {"press_type": "single", "time": int((NOW - 1.2) * 1000)})])


class G400PressPathStatusTests(unittest.IsolatedAsyncioTestCase):
    """The doorbell is unavailable while presses cannot arrive."""

    def test_hub_starts_not_ready(self):
        hub = g400.G400PressHub()
        self.assertFalse(hub.ready)
        self.assertEqual(hub.problem, "starting")

    def test_hub_tells_listeners_only_when_ready_changes(self):
        hub = g400.G400PressHub()
        calls = []
        hub.add_status_listener(lambda: calls.append(hub.ready))
        self.assertFalse(hub.set_status(False, "bridge_stream_down"))
        self.assertEqual(hub.problem, "bridge_stream_down")
        self.assertEqual(calls, [])
        self.assertTrue(hub.set_status(True))
        self.assertIsNone(hub.problem)
        self.assertFalse(hub.set_status(True))
        self.assertTrue(hub.set_status(False))
        self.assertEqual(hub.problem, "unknown")
        self.assertEqual(calls, [True, False])

    def test_removed_or_failing_status_listener_does_not_stop_the_next(self):
        hub = g400.G400PressHub()
        calls = []

        def broken():
            raise RuntimeError("boom")

        remove = hub.add_status_listener(lambda: calls.append("removed"))
        hub.add_status_listener(broken)
        hub.add_status_listener(lambda: calls.append("kept"))
        remove()
        with self.assertLogs(LOGGER_NAME, logging.ERROR):
            hub.set_status(True)
        self.assertEqual(calls, ["kept"])

    async def test_entity_is_available_only_while_presses_can_arrive(self):
        hub = g400.G400PressHub()
        entity = event_module.AqaraG400DoorbellEvent(hub, DID, "Front Door", MODEL)
        await entity.async_added_to_hass()
        self.assertFalse(entity.available)
        hub.set_status(True)
        self.assertTrue(entity.available)
        self.assertEqual(entity._write_count, 1)
        hub.set_status(False, "bridge_not_ready")
        self.assertFalse(entity.available)
        self.assertEqual(entity._write_count, 2)
        self.assertEqual(getattr(entity, "_triggered_events", []), [])

    async def test_ready_only_once_the_stream_connects(self):
        manager, hub = _manager()
        await manager.async_start()
        self.assertFalse(hub.ready)
        self.assertEqual(hub.problem, "bridge_stream_down")
        with self.assertLogs(LOGGER_NAME, logging.INFO) as logs:
            manager._set_sse_connected(True)
        self.assertTrue(hub.ready)
        self.assertIsNone(hub.problem)
        self.assertIn("presses can arrive", "\n".join(logs.output))

    async def test_short_stream_drop_is_not_reported(self):
        manager, hub = _manager()
        await manager.async_start()
        manager._set_sse_connected(True)
        manager._set_sse_connected(False)
        self.assertTrue(hub.ready)
        [timer] = manager._hass.loop.pending()
        self.assertEqual(timer.delay, g400.G400_STATUS_GRACE_SECONDS)
        manager._set_sse_connected(True)
        self.assertEqual(manager._hass.loop.pending(), [])
        manager._hass.loop.fire()
        self.assertTrue(hub.ready)

    async def test_long_stream_drop_makes_the_doorbell_unavailable(self):
        manager, hub = _manager()
        await manager.async_start()
        manager._set_sse_connected(True)
        manager._set_sse_connected(False)
        with self.assertLogs(LOGGER_NAME, logging.WARNING) as logs:
            manager._hass.loop.fire()
        self.assertFalse(hub.ready)
        self.assertEqual(hub.problem, "bridge_stream_down")
        self.assertIn("cannot arrive: bridge_stream_down", "\n".join(logs.output))
        manager._set_sse_connected(True)
        self.assertTrue(hub.ready)

    async def test_refused_subscription_keeps_it_unavailable_until_a_retry_works(self):
        api = _Api(subscribe_response={"code": 304, "message": "Device permission denied"})
        manager, hub = _manager(api=api)
        with self.assertLogs(LOGGER_NAME, logging.ERROR):
            await manager.async_start()
        manager._set_sse_connected(True)
        self.assertFalse(hub.ready)
        self.assertEqual(hub.problem, "not_subscribed")
        api.subscribe_response = {"code": 0, "requestId": "req-2"}
        await manager._refresh_g400_health()
        self.assertTrue(hub.ready)
        self.assertEqual([call[0] for call in api.calls].count("subscribe_traits"), 2)

    async def test_unhealthy_bridge_makes_it_unavailable_after_the_grace(self):
        session = _Session(HEALTH_BETA)
        manager, hub = _manager(session=session)
        await manager.async_start()
        manager._set_sse_connected(True)
        session.health = {"status": "UP", "rocketmqStarted": False, "lastError": "no route"}
        with self.assertLogs(LOGGER_NAME, logging.WARNING):
            await manager._refresh_g400_health()
        self.assertTrue(hub.ready)
        with self.assertLogs(LOGGER_NAME, logging.WARNING):
            manager._hass.loop.fire()
        self.assertFalse(hub.ready)
        self.assertEqual(hub.problem, "bridge_not_ready")
        session.health = HEALTH_BETA
        await manager._refresh_g400_health()
        self.assertTrue(hub.ready)
        self.assertEqual([call[0] for call in manager._api.calls].count("subscribe_traits"), 1)

    async def test_routine_health_checks_are_quiet(self):
        manager, hub = _manager()
        await manager.async_start()
        manager._set_sse_connected(True)
        with self.assertNoLogs(LOGGER_NAME, logging.INFO):
            await manager._refresh_g400_health()
        self.assertTrue(hub.ready)

    async def test_stop_makes_it_unavailable_and_drops_the_timer(self):
        manager, hub = _manager()
        await manager.async_start()
        manager._set_sse_connected(True)
        manager._set_sse_connected(False)
        manager._listen_task = None
        await manager.async_stop()
        self.assertFalse(hub.ready)
        self.assertEqual(hub.problem, "stopped")
        self.assertEqual(manager._hass.loop.pending(), [])

    async def test_a_press_that_arrives_proves_presses_can_arrive(self):
        session = _Session(HEALTH_BETA)
        manager, hub = _manager(session=session)
        presses = _listen(hub)
        await manager.async_start()
        manager._set_sse_connected(True)
        session.health = {"status": "DOWN", "rocketmqStarted": False}
        with self.assertLogs(LOGGER_NAME, logging.WARNING):
            await manager._refresh_g400_health()
            manager._hass.loop.fire()
        self.assertFalse(hub.ready)
        order = []
        hub.add_status_listener(lambda: order.append(("status", hub.ready)))
        hub.add_listener(DID, lambda press: order.append(("press", hub.ready)))
        manager._apply_events("batch", [_event(0, msg_id="proof")])
        self.assertTrue(hub.ready)
        self.assertEqual(len(presses), 1)
        self.assertEqual(order, [("status", True), ("press", True)])

    async def test_manager_without_a_g400_leaves_the_hub_alone(self):
        manager, hub = _manager(doorbells=[])
        await manager.async_start()
        manager._set_sse_connected(True)
        manager._set_sse_connected(False)
        self.assertEqual(hub.problem, "starting")
        self.assertEqual(manager._hass.loop.pending(), [])
        self.assertNotIn("Aqara G400 press path monitor", manager._hass.background)



if __name__ == "__main__":
    unittest.main()
