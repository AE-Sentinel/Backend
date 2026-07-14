from __future__ import annotations

import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from repositories.app_repository import InMemoryAppRepository
from services import command_service, sensor_presence


class SensorPresenceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InMemoryAppRepository(seed=False)
        command_service.create_bollard(
            self.repo,
            {
                "bollardId": "bollard-01",
                "siteId": "busan",
                "berthId": "PNC-1",
                "positionM": 0,
            },
        )
        command_service.create_line(
            self.repo,
            {
                "lineId": "mooring-01",
                "siteId": "busan",
                "berthId": "PNC-1",
                "bollardId": "bollard-01",
                "sensorMode": "DEVICE",
                "sensorId": "piezo-01",
            },
        )

    @patch("services.sensor_presence.realtime.push")
    def test_lifecycle_connect_and_disconnect_update_line(self, push) -> None:
        connected = sensor_presence.update(
            self.repo,
            {
                "sensorStatus": "CONNECTED",
                "topicSensorId": "piezo-01",
                "clientId": "piezo-01",
                "timestamp": 1783929600000,
            },
        )
        self.assertTrue(connected["deviceOnline"])
        self.assertTrue(self.repo.get_line("mooring-01").deviceOnline)

        disconnected = sensor_presence.update(
            self.repo,
            {
                "sensorStatus": "DISCONNECTED",
                "topicSensorId": "piezo-01",
                "clientId": "piezo-01",
                "timestamp": 1783929660000,
            },
        )
        line = self.repo.get_line("mooring-01")
        self.assertFalse(disconnected["deviceOnline"])
        self.assertFalse(line.deviceOnline)
        self.assertEqual("device.offline", push.call_args.args[1]["type"])

    @patch("services.sensor_presence.realtime.push")
    def test_heartbeat_marks_sensor_online(self, push) -> None:
        result = sensor_presence.update(
            self.repo,
            {
                "sensorStatus": "HEARTBEAT",
                "topicSensorId": "piezo-01",
                "source": {"deviceId": "piezo-01"},
            },
        )
        line = self.repo.get_line("mooring-01")
        self.assertEqual("UPDATED", result["status"])
        self.assertTrue(line.deviceOnline)
        self.assertIsNotNone(line.lastSeenAt)
        self.assertEqual("line.status.updated", push.call_args.args[1]["type"])

    @patch("services.sensor_presence.realtime.push")
    def test_timeout_marks_only_stale_online_sensor_offline(self, push) -> None:
        line = self.repo.get_line("mooring-01")
        line.deviceOnline = True
        line.lastSeenAt = "2026-07-13T08:00:00.000Z"
        self.repo.upsert_line_status(line)

        with patch.dict(os.environ, {"SENSOR_HEARTBEAT_TIMEOUT_SECONDS": "120"}):
            result = sensor_presence.sweep_timeouts(
                self.repo,
                now=datetime(2026, 7, 13, 8, 3, tzinfo=timezone.utc),
            )

        self.assertEqual(["mooring-01"], result["offlineLineIds"])
        self.assertFalse(self.repo.get_line("mooring-01").deviceOnline)
        self.assertEqual("device.offline", push.call_args.args[1]["type"])

    @patch("services.sensor_presence.realtime.push")
    def test_stale_disconnect_does_not_override_newer_heartbeat(self, push) -> None:
        line = self.repo.get_line("mooring-01")
        line.deviceOnline = True
        line.lastSeenAt = "2026-07-13T09:00:00.000Z"
        self.repo.upsert_line_status(line)

        result = sensor_presence.update(
            self.repo,
            {
                "sensorStatus": "DISCONNECTED",
                "topicSensorId": "piezo-01",
                "clientId": "piezo-01",
                "timestamp": 1783931400000,
            },
        )

        self.assertEqual("IGNORED_STALE", result["status"])
        self.assertTrue(self.repo.get_line("mooring-01").deviceOnline)
        push.assert_not_called()

    def test_unassigned_lifecycle_event_is_accepted_without_line_update(self) -> None:
        result = sensor_presence.update(
            self.repo,
            {
                "sensorStatus": "CONNECTED",
                "topicSensorId": "piezo-unassigned",
                "clientId": "piezo-unassigned",
            },
        )
        self.assertEqual("UNASSIGNED", result["status"])


if __name__ == "__main__":
    unittest.main()
