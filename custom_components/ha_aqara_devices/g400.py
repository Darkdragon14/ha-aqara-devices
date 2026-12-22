"""Aqara Doorbell Camera G400 (lumi.camera.agl013): button presses.

The G400 reports its button through Aqara's trait model, not the resource
model the G4 and G410 use. This module names that one trait, builds the
subscription for it, and decides which reports count as a press.

Nothing here imports Home Assistant, so it can be tested on its own.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)

G400_PRESS_ENDPOINT_ID = 9
G400_PRESS_FUNCTION_CODE = "Doorbell"
G400_PRESS_TRAIT_CODE = "ButtonEvent"
G400_PRESS_CODE_PATH = f"{G400_PRESS_ENDPOINT_ID}.{G400_PRESS_FUNCTION_CODE}.{G400_PRESS_TRAIT_CODE}"

# Value of the trait, as Aqara's device data lists it.
G400_PRESS_TYPES = {0: "single", 1: "double"}

G400_EVENT_TYPE_RING = "ring"
G400_TRAIT_ATTACH = "ha_aqara_devices"
G400_TRAIT_MESSAGE_TYPE = "spec_report"
# A message the bridge could not parse and relays whole (bridge capability "raw_message").
RAW_MESSAGE_TYPE = "raw_message"
RAW_MESSAGE_LOG_LIMIT = 2000

# A report older than this is a replay (a bridge restart re-reads Aqara's
# queue), never someone at the door now.
G400_MAX_PRESS_AGE_SECONDS = 120
G400_SEEN_PRESS_CACHE_SIZE = 64
G400_TRAIT_MODEL_TIMEOUT_SECONDS = 15

VERDICT_PRESS = "press"
VERDICT_OTHER_TRAIT = "other_trait"
VERDICT_SNAPSHOT = "snapshot"
VERDICT_FAILED = "failed"
VERDICT_STALE = "stale"
VERDICT_DUPLICATE = "duplicate"


def build_g400_trait_subscriptions(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Subscription payload for spec.config.trait.subscribe, one entry per doorbell."""
    subscriptions: list[dict[str, Any]] = []
    for device in devices:
        did = str(device.get("did") or "").strip()
        if not did:
            continue
        subscriptions.append(
            {
                "deviceId": did,
                "codePaths": [G400_PRESS_CODE_PATH],
                "attach": G400_TRAIT_ATTACH,
            }
        )
    return subscriptions


def g400_press_type(value: Any) -> str:
    """Return single, double or unknown for a ButtonEvent value."""
    if isinstance(value, bool):
        return "unknown"
    if isinstance(value, (int, float)):
        return G400_PRESS_TYPES.get(int(value), "unknown")
    text = str(value or "").strip().lower()
    if not text:
        return "unknown"
    try:
        return G400_PRESS_TYPES.get(int(float(text)), "unknown")
    except ValueError:
        pass
    if "double" in text:
        return "double"
    if "single" in text:
        return "single"
    return "unknown"


def _event_time_seconds(value: Any) -> float | None:
    """Aqara sends milliseconds; accept seconds too."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number / 1000.0 if number > 100_000_000_000 else number


class G400PressFilter:
    """Decides whether one bridge event is a press that should ring now."""

    def __init__(self, now: Callable[[], float] = time.time) -> None:
        self._now = now
        self._seen: dict[str, None] = {}

    def check(self, payload_type: str, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Return (verdict, details). Only VERDICT_PRESS should ring."""
        path = str(payload.get("resourceId") or "")
        details: dict[str, Any] = {"path": path}
        if path != G400_PRESS_CODE_PATH:
            return VERDICT_OTHER_TRAIT, details

        details["press"] = g400_press_type(payload.get("value"))
        event_time = _event_time_seconds(payload.get("time"))
        if event_time is not None:
            details["time"] = payload.get("time")
            details["age"] = round(self._now() - event_time, 1)

        # The bridge replays the last value of every trait to each new
        # listener. That is the previous press, not a new one.
        if str(payload_type or "").strip().lower() == "snapshot":
            return VERDICT_SNAPSHOT, details

        try:
            status = int(payload.get("statusCode", 0) or 0)
        except (TypeError, ValueError):
            status = -1
        if status != 0:
            details["status"] = payload.get("statusCode")
            return VERDICT_FAILED, details

        if "age" in details and details["age"] > G400_MAX_PRESS_AGE_SECONDS:
            return VERDICT_STALE, details

        did = str(payload.get("subjectId") or "")
        msg_id = str(payload.get("msgId") or "").strip()
        key = f"{did}|{msg_id}" if msg_id else f"{did}|{payload.get('time')}|{payload.get('value')!r}"
        if key in self._seen:
            return VERDICT_DUPLICATE, details
        self._seen[key] = None
        while len(self._seen) > G400_SEEN_PRESS_CACHE_SIZE:
            self._seen.pop(next(iter(self._seen)))
        return VERDICT_PRESS, details


def _first_text(*values: Any) -> str:
    for value in values:
        if isinstance(value, bool) or value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _raw_code_path(item: dict[str, Any]) -> str:
    """Trait or resource path of one item of a raw message, however the item spells it."""
    endpoint_id = item.get("endpointId")
    function_code = _first_text(item.get("functionCode"))
    trait_code = _first_text(item.get("traitCode"))
    if endpoint_id is not None and not isinstance(endpoint_id, bool) and function_code and trait_code:
        return f"{_first_text(endpoint_id)}.{function_code}.{trait_code}"
    return _first_text(item.get("codePath"), item.get("resourceId"))


def g400_reports_from_raw_message(message: Any, dids: set[str]) -> list[dict[str, Any]]:
    """Reports about known G400 doorbells inside a message the bridge relayed whole.

    Each report has the shape of a bridge event (subjectId, resourceId, value, time,
    statusCode, msgId), so the press filter treats it like any other report.
    """
    if not isinstance(message, dict):
        return []
    data = message.get("data")
    if isinstance(data, list):
        items = [item for item in data if isinstance(item, dict)]
    elif isinstance(data, dict):
        items = [data]
    else:
        items = [message]

    reports: list[dict[str, Any]] = []
    for item in items:
        did = _first_text(
            item.get("deviceId"), item.get("did"), item.get("subjectId"),
            message.get("deviceId"), message.get("did"), message.get("subjectId"),
        )
        path = _raw_code_path(item)
        if did not in dids or not path:
            continue
        item_time = item.get("time")
        reports.append(
            {
                "type": RAW_MESSAGE_TYPE,
                "subjectId": did,
                "resourceId": path,
                "value": item.get("value"),
                "time": message.get("time") if item_time in (None, "") else item_time,
                "statusCode": item.get("statusCode", 0),
                "msgId": message.get("msgId"),
            }
        )
    return reports


def describe_raw_message(message: Any) -> str:
    """The message as text for the log: the account id hidden, the length capped."""
    if isinstance(message, dict) and "openId" in message:
        message = {**message, "openId": "<hidden>"}
    text = repr(message)
    if len(text) > RAW_MESSAGE_LOG_LIMIT:
        text = text[:RAW_MESSAGE_LOG_LIMIT] + f"... ({len(text) - RAW_MESSAGE_LOG_LIMIT} more characters)"
    return text


# How long the press path may be down before the doorbell shows as unavailable,
# and how often the bridge's health page is read while it runs.
G400_STATUS_GRACE_SECONDS = 60
G400_HEALTH_INTERVAL_SECONDS = 120


class G400PressHub:
    """Hands presses from the push manager to the doorbell event entities.

    It also carries whether presses can arrive at all: the bridge is healthy,
    its event stream is connected and Aqara accepted the button subscription.
    The entities are unavailable while they cannot.
    """

    def __init__(self) -> None:
        self._listeners: dict[str, list[Callable[[dict[str, Any]], None]]] = {}
        self._status_listeners: list[Callable[[], None]] = []
        self._ready = False
        self._problem: str | None = "starting"

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def problem(self) -> str | None:
        """Why presses cannot arrive, or None while they can."""
        return self._problem

    def add_status_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._status_listeners.append(listener)

        def _remove() -> None:
            if listener in self._status_listeners:
                self._status_listeners.remove(listener)

        return _remove

    def set_status(self, ready: bool, problem: str | None = None) -> bool:
        """Record whether presses can arrive. Returns True when ready changed."""
        problem = None if ready else (problem or "unknown")
        if ready == self._ready and problem == self._problem:
            return False
        changed = ready != self._ready
        self._ready = ready
        self._problem = problem
        if changed:
            for listener in list(self._status_listeners):
                try:
                    listener()
                except Exception:  # noqa: BLE001 - one entity must not stop the others
                    _LOGGER.exception("Aqara G400 status listener failed")
        return changed

    def add_listener(self, did: str, listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        listeners = self._listeners.setdefault(did, [])
        listeners.append(listener)

        def _remove() -> None:
            if listener in listeners:
                listeners.remove(listener)

        return _remove

    def fire(self, did: str, press: dict[str, Any]) -> int:
        """Call every listener for this doorbell. Returns how many were called."""
        called = 0
        for listener in list(self._listeners.get(did, [])):
            try:
                listener(dict(press))
            except Exception:  # noqa: BLE001 - one entity must not stop the others
                _LOGGER.exception("Aqara G400 press listener failed for %s", did)
            called += 1
        return called


def g400_model_traits(response: Any, model: str) -> list[dict[str, Any]]:
    """Traits Aqara lists for a model, from spec.query.qlinkmodel.config.

    Each item: {"path", "readable", "writable", "subscribable"}.
    """
    if not isinstance(response, dict):
        return []
    result = response.get("result")
    data = result.get("data") if isinstance(result, dict) and "data" in result else result
    entry: Any = None
    if isinstance(data, dict):
        entry = data.get(model)
        if entry is None and data.get("model") == model:
            entry = data
    elif isinstance(data, list):
        entry = next((item for item in data if isinstance(item, dict) and item.get("model") == model), None)
    if not isinstance(entry, dict):
        return []

    traits: list[dict[str, Any]] = []
    for endpoint in entry.get("endpoints") or []:
        if not isinstance(endpoint, dict):
            continue
        endpoint_id = endpoint.get("endpointId")
        for function in endpoint.get("functions") or []:
            if not isinstance(function, dict):
                continue
            function_code = function.get("functionCode")
            for trait in function.get("traits") or []:
                if not isinstance(trait, dict):
                    continue
                parameter = trait.get("parameter") if isinstance(trait.get("parameter"), dict) else {}
                traits.append(
                    {
                        "path": f"{endpoint_id}.{function_code}.{trait.get('traitCode')}",
                        "readable": parameter.get("readable"),
                        "writable": parameter.get("writable"),
                        "subscribable": parameter.get("subscribable"),
                    }
                )
    return traits


async def async_log_g400_trait_model(api: Any, models: set[str]) -> None:
    """Log, once at setup, what Aqara's developer API says about the G400's traits.

    Best effort: it only reads, and a failure changes nothing else.
    """
    try:
        response = await asyncio.wait_for(
            api.query_qlink_model_config(sorted(models)),
            timeout=G400_TRAIT_MODEL_TIMEOUT_SECONDS,
        )
    except Exception as err:  # noqa: BLE001 - diagnostics only
        _LOGGER.warning("Aqara G400: could not read the trait list from Aqara: %r", err)
        return

    if not isinstance(response, dict) or str(response.get("code")) != "0":
        _LOGGER.warning(
            "Aqara G400: Aqara refused the trait list request: code=%s message=%s",
            response.get("code") if isinstance(response, dict) else None,
            response.get("message") if isinstance(response, dict) else None,
        )
        return

    for model in sorted(models):
        traits = g400_model_traits(response, model)
        if not traits:
            _LOGGER.warning("Aqara G400: Aqara's developer API lists no traits for model %s", model)
            continue
        press = next((trait for trait in traits if trait["path"] == G400_PRESS_CODE_PATH), None)
        _LOGGER.info(
            "Aqara G400: model %s has %s trait(s); press trait %s: %s; subscribable: %s",
            model,
            len(traits),
            G400_PRESS_CODE_PATH,
            "not listed"
            if press is None
            else f"readable={press['readable']} writable={press['writable']} subscribable={press['subscribable']}",
            sorted(trait["path"] for trait in traits if trait["subscribable"]),
        )
