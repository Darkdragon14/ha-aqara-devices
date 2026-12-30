"""On-demand, anonymized bridge traffic diagnostics for a config entry."""

from datetime import date, datetime, timedelta, timezone
from math import isfinite
import re
from typing import Any

from aiohttp import ClientError

from .bridge_specs import FP2_GROUP_SPEC_MAPS
from .const import DOMAIN, FP2_MODEL

_FP2 = {rid: spec for group in FP2_GROUP_SPEC_MAPS.values() for rid, spec in group.items()}
_MONTHLY_BUDGET = 100_000


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Invalid counter")
    return value


def _history(values: dict) -> dict[str, int]:
    return {date.fromisoformat(day).isoformat(): _count(n) for day, n in values.items()}


def _trend(history: dict, days: list[str]) -> dict:
    """Compare yesterday with up to seven previous complete UTC days."""
    if len(days) < 3:
        return {}
    baseline = sum(history.get(day, 0) for day in days[:-1]) / (len(days) - 1)
    recent = history.get(days[-1], 0)
    return {
        "yesterday": recent,
        "previous_daily_average": round(baseline, 1),
        "spike": recent >= 100 and recent >= 2 * baseline,
    }


def _resource(row: dict, expected: set, fp2: bool, days: list[str]) -> dict:
    rid = row["resourceId"]
    count = _count(row["count"])
    unchanged = _count(row["unchanged"])
    interval = row["averageIntervalSeconds"]
    if interval is not None and (
        type(interval) not in (float, int) or not isfinite(interval) or interval < 0
    ):
        raise ValueError("Invalid interval")
    history = _history(row["dailyEvents"])
    subscribed = (row["subjectId"], rid) in expected
    spec = _FP2.get(rid, {}) if fp2 else {}
    trend = _trend(history, days)
    findings = []
    if trend.get("spike"):
        findings.append("Yesterday's event count at least doubled. Check for changes on that date.")
    if not subscribed:
        findings.append("Not currently requested by this entry. Check past subscriptions and other clients.")
    if count >= 10 and unchanged >= 0.9 * count:
        findings.append("At least 90% repeat the previous value. Check for periodic reports or redelivery.")
    if subscribed and count >= 10:
        key = spec.get("key", "")
        if key == "people_counting_by_mins":
            findings.append("FP2 reports this maximum once a minute, even though it is not a live count.")
        if key in {"people_counting_by_mins", "all_zone_statistics"} or key.startswith("zone"):
            findings.append("If unused, disable this statistic, not the separate presence or detection area sensor.")
        elif key == "lux":
            findings.append("Check light fluctuations and automations before disabling illuminance.")
    return {
        "resource_id": rid if re.fullmatch(r"\d+\.\d+\.\d+", rid) else None,
        "sensor": spec.get("name") or spec.get("key"),
        "requested_now": subscribed,
        "events": count,
        "unchanged": unchanged,
        "average_interval_seconds": interval,
        "daily_events_utc": history,
        "trend": trend,
        "findings": findings,
    }


def _report(stats: dict, data: dict, now: datetime) -> dict:
    uptime = _count(stats["uptimeSeconds"])
    raw = _count(stats["rawMessageCount"])
    duplicates = _count(stats["duplicateMessages"])
    daily = _history(stats["dailyMessages"])
    # Skip the two partial days at the edges of the observation window.
    start = (now - timedelta(seconds=uptime)).date()
    days = [
        (now.date() - timedelta(days=i)).isoformat()
        for i in range(min(8, (now.date() - start).days - 1), 0, -1)
    ]
    expected = {
        (item["subjectId"], rid)
        for item in data["active_subscriptions"]
        for rid in item["resourceIds"]
    }
    fp2_ids = {d["did"] for d in data["presence_devices"] if d.get("model") == FP2_MODEL}
    devices = {}
    for row in stats["resources"]:
        did = row["subjectId"]
        rows = devices.setdefault(did, [])
        resource = _resource(row, expected, did in fp2_ids, days)
        if resource["resource_id"] is None:
            # The bridge keeps resource pairs in first-seen order, independent of volume.
            resource["resource_id"] = f"Resource {len(rows) + 1}"
        rows.append(resource)

    ranked = []
    for did, rows in devices.items():
        ranked.append({
            "device": f"Device {len(ranked) + 1}",
            "model": "FP2" if did in fp2_ids else "other",
            "events": sum(row["events"] for row in rows),
            "resources": sorted(rows, key=lambda row: row["events"], reverse=True),
        })

    projection = round(raw * 30 * 86400 / uptime) if uptime >= 3600 else None
    findings = []
    if uptime < 48 * 3600:
        findings.append("Short sample. Collect 48 uninterrupted hours of normal traffic from the first paired readings.")
    if projection is not None and projection > _MONTHLY_BUDGET:
        findings.append("Above the example monthly budget. Review the highest-volume resources first.")
    if duplicates:
        findings.append("Repeated message IDs observed. Check bridge redelivery; billing impact is unknown.")
    if stats["truncated"] is True:
        findings.append("Tracking limits reached. Duplicate detection or resource details may be incomplete.")
    return {
        "scope": "Whole bridge since restart. Events are not billed calls. Compare with the Aqara portal.",
        "uptime_seconds": uptime,
        "raw_messages": raw,
        "repeated_message_ids": duplicates,
        "daily_messages_utc": daily,
        "trend": _trend(daily, days),
        "projected_raw_messages_30_days": projection,
        "example_monthly_budget": _MONTHLY_BUDGET,
        "findings": findings,
        "devices": sorted(ranked, key=lambda device: device["events"], reverse=True),
    }


async def async_get_config_entry_diagnostics(hass, entry) -> dict[str, Any]:
    """Never export the original payload, connection settings or subject IDs."""
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    manager = data.get("bridge_manager")
    if manager is None:
        return {"status": "Integration not loaded"}
    try:
        stats = await manager.async_message_stats()
        if stats is None:
            return {"status": "Update the bridge to a version with /stats"}
        return _report(stats, data, datetime.now(timezone.utc))
    except (ClientError, TimeoutError, OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return {"status": "Unable to read bridge statistics. Check bridge version, connection and token."}
