from datetime import datetime, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

if __package__:
    from .test_g410_events import diagnostics, push_module
else:
    from test_g410_events import diagnostics, push_module


class MessageDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = push_module.AqaraBridgePushManager.__new__(push_module.AqaraBridgePushManager)
        self.manager._bridge_url = "http://bridge"
        self.manager._bridge_token = "secret"
        self.manager._session = MagicMock()
        self.response = self.manager._session.get.return_value.__aenter__.return_value
        self.response.status = 200
        self.data = {
            "presence_devices": [{"did": "private", "model": diagnostics.FP2_MODEL}],
            "active_subscriptions": [{"subjectId": "private", "resourceIds": ["13.121.85", "3.1.85"]}],
            "bridge_manager": self.manager,
        }
        self.hass = SimpleNamespace(data={diagnostics.DOMAIN: {"entry": self.data}})
        self.stats = {
            "uptimeSeconds": 5 * 86400,
            "rawMessageCount": 20000,
            "duplicateMessages": 20,
            "dailyMessages": {"2026-12-17": 3000, "2026-12-18": 9000, "2026-12-19": 10},
            "truncated": True,
            "resources": [],
        }

    async def download(self):
        with patch.object(push_module, "ClientTimeout", return_value=10):
            return await diagnostics.async_get_config_entry_diagnostics(self.hass, SimpleNamespace(entry_id="entry"))

    def test_ranked_anonymized_breakdown(self):
        for did, rid, count in [
            ("other-private", "private", 7), ("private", "3.1.85", 10), ("private", "13.121.85", 25000)
        ]:
            self.stats["resources"].append({
                "subjectId": did,
                "resourceId": rid,
                "count": count,
                "unchanged": count - 1,
                "averageIntervalSeconds": 17.3,
                "dailyEvents": {"2026-12-18": count - 1},
                "value": "private",
            })
        result = diagnostics._report(self.stats, self.data, datetime(2026, 12, 19, 12, tzinfo=timezone.utc))
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(result["projected_raw_messages_30_days"], 120000)
        self.assertEqual(result["trend"]["yesterday"], 9000)
        self.assertTrue(result["trend"]["spike"])
        self.assertEqual(len(result["findings"]), 3)
        fp2, other = result["devices"]
        self.assertEqual(fp2["events"], 25010)
        statistic, presence = fp2["resources"]
        self.assertEqual(statistic["sensor"], "Zone 1 People Count (10s)")
        self.assertTrue(statistic["trend"]["spike"])
        self.assertTrue(statistic["requested_now"])
        self.assertIn("disable this statistic", str(statistic["findings"]))
        self.assertNotIn("disable", str(presence["findings"]))
        self.assertFalse(other["resources"][0]["requested_now"])

    def test_aliases_follow_first_distinct_subject_not_volume_across_runs(self):
        self.data["presence_devices"].append({"did": "second", "model": diagnostics.FP2_MODEL})
        first = dict(subjectId="private", resourceId="3.1.85", count=5, unchanged=0,
                     averageIntervalSeconds=10, dailyEvents={})
        second = dict(first, subjectId="second", count=100)
        for rows, loudest in [
            ([first, dict(first, resourceId="3.2.85"), second], "Device 2"),
            ([second, first], "Device 1"),
        ]:
            self.stats["resources"] = rows
            report = diagnostics._report(self.stats, self.data, datetime.now(timezone.utc))
            self.assertEqual(len(report["devices"]), 2)
            self.assertEqual(report["devices"][0]["device"], loudest)
            self.assertEqual(report["devices"][0]["events"], 100)

    def test_private_traits_keep_distinct_aliases_when_volume_changes(self):
        first = dict(subjectId="private", resourceId="0.lock.LockState", count=3,
                     unchanged=0, averageIntervalSeconds=10, dailyEvents={})
        second = dict(first, resourceId="0.lock.DoorState", count=5)
        self.stats["resources"] = [first, second]
        for count, order in [(3, ["Resource 2", "Resource 1"]), (7, ["Resource 1", "Resource 2"])]:
            first["count"] = count
            report = diagnostics._report(self.stats, self.data, datetime.now(timezone.utc))
            resources = report["devices"][0]["resources"]
            self.assertEqual([item["resource_id"] for item in resources], order)
            self.assertNotIn("0.lock", json.dumps(report))

    def test_unexpected_on_bed_is_identified_as_presence(self):
        row = diagnostics._resource({
            "subjectId": "private",
            "resourceId": "3.52.85",
            "count": 20,
            "unchanged": 19,
            "averageIntervalSeconds": 10,
            "dailyEvents": {},
        }, set(), True, [])
        self.assertEqual(row["sensor"], "On Bed")
        self.assertFalse(row["requested_now"])
        self.assertNotIn("disable", str(row["findings"]))

    async def test_short_sample_and_authenticated_request(self):
        self.stats.update(uptimeSeconds=10, rawMessageCount=0, dailyMessages={}, duplicateMessages=0)
        self.response.json = AsyncMock(return_value=self.stats)
        result = await self.download()
        self.assertIsNone(result["projected_raw_messages_30_days"])
        self.assertEqual(result["trend"], {})
        self.manager._session.get.assert_called_once_with(
            "http://bridge/stats", headers={"Authorization": "Bearer secret"}, timeout=10, allow_redirects=False
        )

    async def test_short_sample_warning_requires_48_hours(self):
        self.response.json = AsyncMock(return_value=self.stats)
        for seconds, expected in [(86400, True), (172799, True), (172800, False)]:
            with self.subTest(seconds=seconds):
                self.stats["uptimeSeconds"] = seconds
                findings = (await self.download())["findings"]
                self.assertEqual(any("48 uninterrupted hours" in msg for msg in findings), expected)

    async def test_unavailable_and_malformed_reports(self):
        self.response.status = 404
        self.assertIn("Update", (await self.download())["status"])
        self.response.status = 401
        self.assertIn("Unable", (await self.download())["status"])
        self.response.status = 200
        self.response.json = AsyncMock(side_effect=[{"token": "secret"}, TimeoutError("secret")])
        for _ in range(2):
            self.assertEqual(list(await self.download()), ["status"])
        self.data.clear()
        self.assertEqual(await self.download(), {"status": "Integration not loaded"})
