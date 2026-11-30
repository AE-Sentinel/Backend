from __future__ import annotations

import unittest
from datetime import timedelta
from unittest.mock import patch

from repositories.app_repository import InMemoryAppRepository
from services import command_service, tension_ingest
from test_tension_ingest import NOW, frame


@patch("services.tension_ingest.realtime.push")
@patch("services.alert_service.sns_client.publish_sms", return_value="sms-1")
@patch("services.alert_service.sns_client.publish", return_value="mail-1")
class TensionAlertTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InMemoryAppRepository(seed=False)
        for line_id in ("line-a", "line-b"):
            command_service.create_line(self.repo, {"lineId": line_id, "siteId": "busan", "berthId": "PNC-1"})
        command_service.create_sms_recipient(self.repo, {"name": "on", "phoneNumber": "+821000000001"})
        command_service.create_sms_recipient(self.repo, {"name": "off", "phoneNumber": "+821000000002", "enabled": False})
        command_service.create_sms_recipient(self.repo, {"name": "other site", "phoneNumber": "+821000000003", "siteId": "yard-a"})

    def at(self, seconds: float, alarm: bool):
        t = NOW + timedelta(seconds=seconds)
        return tension_ingest.ingest(self.repo, frame(t, s1=(4, 6200) if alarm else (3, 100), relay=alarm), now=t)

    def test_onset_sends_once_then_cooldown_then_again(self, mail, sms, push) -> None:
        self.assertEqual(len(self.at(0, False)["alerts"]), 0)
        self.assertEqual(len(self.at(1, True)["alerts"]), 1)  # onset
        self.assertEqual(len(self.at(2, True)["alerts"]), 0)  # still in alarm
        self.at(3, False)
        self.assertEqual(len(self.at(60, True)["alerts"]), 0)  # new onset inside 5 min
        self.at(61, False)
        self.assertEqual(len(self.at(400, True)["alerts"]), 1)  # after cooldown
        self.assertEqual(mail.call_count, 2)
        subject, body = mail.call_args.kwargs["subject"], mail.call_args.kwargs["message"]
        self.assertIn("복합센서 경고 line-a", subject)
        self.assertIn("변화량 6,200 ADC count (켜짐 기준 5,000, 해제 기준 1,000)", body)
        self.assertEqual([c.args[0] for c in sms.call_args_list], ["+821000000001", "+821000000001"])  # enabled, all sites
        alerts = self.repo.list_alerts()
        self.assertEqual({a.channel for a in alerts}, {"TENSION_EMAIL+SMS"})
        self.assertEqual(self.repo.list_events(), [])  # not an AI event

    def test_first_frame_in_alarm_is_an_onset_and_failures_do_not_drop_frames(self, mail, sms, push) -> None:
        mail.side_effect = RuntimeError("sns down")
        result = self.at(0, True)
        self.assertEqual(result["lines"]["line-a"], "APPLIED")
        self.assertEqual(result["alerts"], [])
        self.assertEqual(self.repo.get_line("line-a").tension["state"], 4)


if __name__ == "__main__":
    unittest.main()
