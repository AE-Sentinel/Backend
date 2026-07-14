from __future__ import annotations

import unittest
from unittest.mock import patch

from models.records import EventRecord, LineLayout, LineStatus
from services import guidance_service


class ResponseGuidanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.event = EventRecord(
            eventId="evt-1",
            traceId="trc-1",
            lineId="mooring-05",
            siteId="yard-a",
            berthId="berth-01",
            riskLevel="DANGER",
            riskScore=0.9215,
            classProbabilities={"NORMAL": 0.0, "CAUTION": 0.0, "DANGER": 1.0},
            modelVersion="model+policy",
            occurredAt="2026-07-14T09:00:00.000Z",
            createdAt="2026-07-14T09:00:00.100Z",
            features={"amplitudeDbAe": 91.99},
            context={"sensorKind": "piezo", "structuralFreqHz": 30.8, "loadRatio": 0.9215},
        )
        self.line = LineStatus(
            lineId="mooring-05",
            siteId="yard-a",
            berthId="berth-01",
            riskLevel="DANGER",
            riskScore=0.9215,
            updatedAt="2026-07-14T09:00:00.100Z",
            layout=LineLayout(0, 0, 0),
            bollardId="bollard-05",
            vesselId="vessel-02",
        )

    def test_request_matches_current_piezo_event_shape(self) -> None:
        request = guidance_service.build_request(self.event, self.line)
        self.assertEqual("1.0.0", request["schemaVersion"])
        self.assertEqual("bollard-05", request["bollardId"])
        self.assertEqual(30.8, request["context"]["structuralFreqHz"])
        self.assertNotIn("tensionEstimateKn", request["context"])

    @patch("services.guidance_service.guidance_client.invoke")
    @patch("services.guidance_service.config.use_response_guidance", return_value=True)
    def test_agent_cannot_change_confirmed_risk(self, configured, invoke) -> None:
        del configured
        invoke.return_value = {
            "schemaVersion": "1.0.0",
            "type": "response.guidance.generated",
            "traceId": "trc-1",
            "eventId": "evt-1",
            "riskLevel": "CAUTION",
            "guidance": {"headline": "wrong"},
        }

        response = guidance_service.generate(self.event, self.line)

        self.assertEqual("DANGER", response["riskLevel"])
        self.assertEqual("LOW", response["guidance"]["confidence"])
        self.assertFalse(response["alertDispatched"])


if __name__ == "__main__":
    unittest.main()
