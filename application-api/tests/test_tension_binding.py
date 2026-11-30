from __future__ import annotations

import unittest
from datetime import timedelta
from unittest.mock import patch

from common.errors import AppError
from repositories.app_repository import InMemoryAppRepository
from services import command_service, tension_binding, tension_ingest
from test_tension_ingest import NOW, frame


@patch("services.tension_ingest.realtime.push")
class TensionBindingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InMemoryAppRepository(seed=False)
        for line_id in ("line-a", "line-b", "line-c"):
            command_service.create_line(self.repo, {"lineId": line_id, "siteId": "busan", "berthId": "PNC-1"})

    def lines_written(self, push) -> list[str]:
        return [c.args[1]["data"]["lineId"] for c in push.call_args_list]

    def test_without_binding_gateway_line_ids_are_used(self, push) -> None:
        tension_ingest.ingest(self.repo, frame(NOW), now=NOW)
        self.assertEqual(self.lines_written(push), ["line-a", "line-b"])

    def test_web_binding_overrides_gateway_and_clears_old_line(self, push) -> None:
        tension_ingest.ingest(self.repo, frame(NOW), now=NOW)  # gateway default: line-a, line-b
        push.reset_mock()
        out = tension_binding.bind(self.repo, {"channel": 1, "lineId": "line-c"})
        self.assertEqual(out["channels"], [{"channel": 1, "lineId": "line-c"}, {"channel": 2, "lineId": None}])
        later = NOW + timedelta(seconds=1)
        tension_ingest.ingest(self.repo, frame(later, s1=(4, 6200)), now=later)
        self.assertEqual(self.lines_written(push), ["line-c", "line-b"])
        self.assertEqual(self.repo.get_line("line-c").tension["state"], 4)

    def test_moving_a_bound_line_frees_the_other_channel(self, push) -> None:
        tension_binding.bind(self.repo, {"channel": 1, "lineId": "line-c"})
        tension_ingest.ingest(self.repo, frame(NOW), now=NOW)
        self.assertIsNotNone(self.repo.get_line("line-c").tension)
        out = tension_binding.bind(self.repo, {"channel": 2, "lineId": "line-c"})
        self.assertEqual(out["channels"], [{"channel": 1, "lineId": None}, {"channel": 2, "lineId": "line-c"}])
        tension_binding.bind(self.repo, {"channel": 2, "lineId": None})
        self.assertIsNone(self.repo.get_line("line-c").tension)  # unbound line clears at once

    def test_gateway_default_colliding_with_a_binding_is_skipped(self, push) -> None:
        tension_binding.bind(self.repo, {"channel": 1, "lineId": "line-b"})  # gateway still sends ch2 -> line-b
        result = tension_ingest.ingest(self.repo, frame(NOW), now=NOW)
        self.assertEqual(result["lines"], {"line-b": "APPLIED"})
        self.assertEqual(self.repo.get_line("line-b").tension["channel"], 1)

    def test_web_binding_is_a_formal_iot_binding(self, push) -> None:
        tension_binding.bind(self.repo, {"channel": 1, "lineId": "line-a"})
        a = self.repo.get_line("line-a")
        self.assertEqual((a.sensorMode, a.sensorId), ("DEVICE", "factorypulse_gateway_01#1"))
        tension_binding.bind(self.repo, {"channel": 2, "lineId": "line-a"})  # move to channel 2
        self.assertEqual(self.repo.get_line("line-a").sensorId, "factorypulse_gateway_01#2")
        tension_binding.bind(self.repo, {"channel": 2, "lineId": None})
        a = self.repo.get_line("line-a")
        self.assertEqual((a.sensorMode, a.sensorId, a.deviceOnline), ("PENDING", None, False))

    def test_frames_mark_a_bound_line_online(self, push) -> None:
        tension_binding.bind(self.repo, {"channel": 1, "lineId": "line-a"})
        tension_ingest.ingest(self.repo, frame(NOW), now=NOW)
        a = self.repo.get_line("line-a")
        self.assertTrue(a.deviceOnline)
        self.assertIsNotNone(a.lastSeenAt)

    def test_piezo_line_cannot_take_a_load_cell(self, push) -> None:
        command_service.create_line(self.repo, {"lineId": "piezo", "siteId": "busan", "berthId": "PNC-1",
                                                "sensorMode": "DEVICE", "sensorId": "factorypulse_gateway_01"})
        with self.assertRaises(AppError):
            tension_binding.bind(self.repo, {"channel": 1, "lineId": "piezo"})

    def test_iot_lifecycle_updates_every_line_of_the_thing(self, push) -> None:
        from services import sensor_presence

        tension_binding.bind(self.repo, {"channel": 1, "lineId": "line-a"})
        tension_binding.bind(self.repo, {"channel": 2, "lineId": "line-b"})
        with patch("services.sensor_presence.realtime.push"):
            out = sensor_presence.update(self.repo, {"sensorStatus": "CONNECTED", "topicSensorId": "factorypulse_gateway_01",
                                                     "clientId": "factorypulse_gateway_01", "timestamp": 1796000400000})
            self.assertEqual(sorted(out["lineIds"]), ["line-a", "line-b"])
            self.assertTrue(self.repo.get_line("line-b").deviceOnline)
            sensor_presence.update(self.repo, {"sensorStatus": "DISCONNECTED", "topicSensorId": "factorypulse_gateway_01",
                                               "clientId": "factorypulse_gateway_01", "timestamp": 1796000460000})
        self.assertFalse(self.repo.get_line("line-a").deviceOnline)

    def test_invalid_requests(self, push) -> None:
        for body in ({"channel": 3, "lineId": "line-a"}, {"channel": True}, {"channel": 1, "lineId": "missing"}, None):
            with self.assertRaises(AppError):
                tension_binding.bind(self.repo, body)


if __name__ == "__main__":
    unittest.main()
