from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from repositories.app_repository import InMemoryAppRepository
from services import command_service, tension_ingest

NOW = datetime(2026, 11, 30, 1, 0, 0, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def frame(at: datetime, *, s1=(3, 120), s2=(3, 80), seq=1, uptime=6000, relay=False, link="OK") -> dict:
    event = {
        "schemaVersion": "tension.frame.v1",
        "topicSensorId": "gw-01",
        "source": {"deviceId": "gw-01", "transport": "HC06"},
        "link": link,
        "observedAt": iso(at),
        "channels": [
            {"channel": 1, "lineId": "line-a", "state": s1[0], "change": s1[1], "onCount": 5000, "offCount": 1000},
            {"channel": 2, "lineId": "line-b", "state": s2[0], "change": s2[1], "onCount": 5000, "offCount": 1000},
        ],
    }
    if link == "OK":
        state = 4 if relay else 3
        event["device"] = {"seq": seq, "uptimeMs": uptime, "state": state, "armed": True, "relay": relay}
    return event


@patch("services.tension_ingest.realtime.push")
class TensionIngestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InMemoryAppRepository(seed=False)
        command_service.create_bollard(
            self.repo, {"bollardId": "b-01", "siteId": "busan", "berthId": "PNC-1", "positionM": 0}
        )
        for line_id in ("line-a", "line-b"):
            command_service.create_line(
                self.repo,
                {"lineId": line_id, "siteId": "busan", "berthId": "PNC-1", "bollardId": "b-01"},
            )

    def ingest(self, event):
        return tension_ingest.ingest(self.repo, event, now=NOW)

    def test_sensor1_alarm_maps_to_line_a_only_and_keeps_ai_risk(self, push) -> None:
        result = self.ingest(frame(NOW, s1=(4, 6200), relay=True))
        self.assertEqual(result["lines"], {"line-a": "APPLIED", "line-b": "APPLIED"})
        a, b = self.repo.get_line("line-a"), self.repo.get_line("line-b")
        self.assertEqual((a.tension["state"], a.tension["change"], a.tension["relay"]), (4, 6200, True))
        self.assertEqual(b.tension["state"], 3)
        self.assertEqual(a.riskLevel, "NORMAL")  # AI risk untouched
        self.assertEqual(push.call_count, 2)
        msg = push.call_args_list[0].args[1]
        self.assertEqual(msg["type"], "tension.reading.received")
        self.assertEqual(msg["data"]["lineId"], "line-a")

    def test_duplicate_and_out_of_order_frames_are_ignored(self, push) -> None:
        self.ingest(frame(NOW, seq=5))
        dup = self.ingest(frame(NOW, seq=5))
        older = self.ingest(frame(NOW - timedelta(milliseconds=500), seq=4, s1=(4, 9000)))
        self.assertEqual(dup["lines"]["line-a"], "STALE")
        self.assertEqual(older["lines"]["line-a"], "STALE")
        self.assertEqual(self.repo.get_line("line-a").tension["seq"], 5)
        self.assertEqual(push.call_count, 2)

    def test_arduino_reboot_seq_reset_is_accepted_by_gateway_time(self, push) -> None:
        self.ingest(frame(NOW, seq=900, uptime=450000))
        rebooted = self.ingest(frame(NOW + timedelta(seconds=1), seq=0, uptime=300))
        self.assertEqual(rebooted["lines"]["line-a"], "APPLIED")
        self.assertEqual(self.repo.get_line("line-a").tension["seq"], 0)

    def test_link_lost_frame_replaces_values(self, push) -> None:
        self.ingest(frame(NOW, s1=(4, 7000), relay=True))
        self.ingest(frame(NOW + timedelta(seconds=3), link="LOST"))
        t = self.repo.get_line("line-a").tension
        self.assertEqual(t["link"], "LOST")
        self.assertNotIn("state", t)
        self.assertNotIn("relay", t)

    def test_no_measurement_is_stored_as_none(self, push) -> None:
        self.ingest(frame(NOW, s1=(5, -1)))
        self.assertIsNone(self.repo.get_line("line-a").tension["change"])

    def test_stale_backlog_is_ignored_and_future_rejected(self, push) -> None:
        stale = self.ingest(frame(NOW - timedelta(seconds=30)))
        self.assertEqual(stale["status"], "IGNORED")
        with self.assertRaises(ValueError):
            self.ingest(frame(NOW + timedelta(seconds=30)))
        push.assert_not_called()

    def test_unknown_line_does_not_block_the_other_channel(self, push) -> None:
        event = frame(NOW)
        event["channels"][1]["lineId"] = "missing"
        result = self.ingest(event)
        self.assertEqual(result["lines"], {"line-a": "APPLIED", "missing": "NO_LINE"})

    def test_invalid_frames_are_rejected(self, push) -> None:
        cases = []
        same = frame(NOW)
        same["channels"][1]["lineId"] = "line-a"
        cases.append(same)
        bad_state = frame(NOW, s1=(7, 0))
        cases.append(bad_state)
        spoof = frame(NOW)
        spoof["source"]["deviceId"] = "other"
        cases.append(spoof)
        one = frame(NOW)
        one["channels"].pop()
        cases.append(one)
        no_device = frame(NOW)
        no_device.pop("device")
        cases.append(no_device)
        for event in cases:
            with self.assertRaises((ValueError, KeyError)):
                self.ingest(event)
        push.assert_not_called()

    def test_tension_survives_full_line_rewrite(self, push) -> None:
        self.ingest(frame(NOW, s1=(4, 6000), relay=True))
        from repositories.app_repository import _line_from_dict

        stored = _line_from_dict(self.repo.get_line("line-a").to_dict())  # DynamoDB put_item round trip
        self.assertEqual(stored.tension["state"], 4)


if __name__ == "__main__":
    unittest.main()
