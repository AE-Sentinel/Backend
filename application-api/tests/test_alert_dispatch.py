from __future__ import annotations

import unittest
from unittest.mock import patch

from models.records import EventRecord, LineLayout, LineStatus, SmsRecipientRecord
from repositories.app_repository import InMemoryAppRepository
from services import alert_service


class AlertDispatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InMemoryAppRepository(seed=False)
        self.line = LineStatus(
            lineId="mooring-05",
            siteId="yard-a",
            berthId="berth-01",
            riskLevel="CAUTION",
            riskScore=0.62,
            updatedAt="2026-07-14T09:00:00.000Z",
            layout=LineLayout(0, 0, 0),
        )
        self.event = EventRecord(
            eventId="evt-alert-1",
            traceId="trc-alert-1",
            lineId="mooring-05",
            siteId="yard-a",
            berthId="berth-01",
            riskLevel="CAUTION",
            riskScore=0.62,
            classProbabilities={"NORMAL": 0.1, "CAUTION": 0.85, "DANGER": 0.05},
            modelVersion="model+policy",
            occurredAt="2026-07-14T09:00:00.000Z",
            createdAt="2026-07-14T09:00:00.100Z",
            responseGuidance={
                "guidance": {
                    "headline": "5번 계류삭 주의. 현장 점검",
                    "situation": "구조 진동수가 상승했습니다.",
                    "immediateActions": ["육안 점검"],
                    "followupActions": ["추세 확인"],
                    "citations": ["approved.pdf"],
                }
            },
        )
        for recipient in (
            SmsRecipientRecord(
                recipientId="sms-ok", name="관리자", phoneNumber="+821011111111",
                siteId="yard-a", berthId="berth-01", enabled=True, smsOptIn=True,
                createdAt="now", updatedAt="now",
            ),
            SmsRecipientRecord(
                recipientId="sms-no-opt", name="미동의", phoneNumber="+821022222222",
                siteId="yard-a", enabled=True, smsOptIn=False,
                createdAt="now", updatedAt="now",
            ),
        ):
            self.repo.put_sms_recipient(recipient)

    @patch("services.alert_service.realtime.push")
    @patch("services.alert_service.sns_client.publish_sms", return_value="sms-id")
    @patch("services.alert_service.sns_client.publish", return_value="topic-id")
    def test_guidance_drives_email_sms_and_websocket(self, publish, publish_sms, push) -> None:
        alert = alert_service.dispatch(self.repo, self.event, self.line)

        self.assertIsNotNone(alert)
        self.assertEqual(1, alert.smsRecipientCount)
        self.assertEqual("SNS_EMAIL+SMS", alert.channel)
        self.assertIn("[즉시 조치]", publish.call_args.kwargs["message"])
        publish_sms.assert_called_once()
        self.assertEqual("5번 계류삭 주의. 현장 점검", self.repo.get_event("evt-alert-1").alertMessage)
        message = push.call_args.args[1]
        self.assertEqual("alert.sent", message["type"])
        self.assertEqual(1, message["data"]["smsRecipientCount"])

        duplicate = alert_service.dispatch(self.repo, self.event, self.line)
        self.assertIsNone(duplicate)
        self.assertEqual(1, publish.call_count)


if __name__ == "__main__":
    unittest.main()
