from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from handlers import piezo
from models import contracts
from repositories.app_repository import InMemoryAppRepository
from services import command_service, inference_service, piezo_adapter, sensor_presence, validation_service


def raw_reading(sensor_id: str = "piezo-01", event_id: str = "evt-piezo-1") -> dict:
    return {
        "schemaVersion": "1.0.0",
        "eventType": "piezo.frequency.detected",
        "eventId": event_id,
        "traceId": f"trc-{event_id}",
        "occurredAt": "2026-07-13T09:00:00.000Z",
        "sentAt": "2026-07-13T09:00:00.120Z",
        "source": {
            "account": "iot",
            "service": "esp32-piezo",
            "deviceId": sensor_id,
        },
        "payload": {"freqHz": 28.5},
        # Injected by SELECT *, topic(2) AS topicSensorId in the IoT Rule.
        "topicSensorId": sensor_id,
    }


class PiezoIngestionTest(unittest.TestCase):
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

    @patch("handlers.piezo.inference_service.run")
    @patch("handlers.piezo.sensor_presence.publish_piezo_reading")
    @patch("handlers.piezo.get_repository")
    @patch.dict(os.environ, {"PIEZO_MAX_EVENT_AGE_SECONDS": "0"})
    def test_handler_resolves_line_from_sensor_assignment(self, get_repository, publish, run) -> None:
        get_repository.return_value = self.repo
        run.return_value = {"eventId": "evt-piezo-1", "riskLevel": "NORMAL"}

        result = piezo.handler(raw_reading())

        self.assertEqual("OK", result["status"])
        validated = run.call_args.args[1]
        self.assertEqual("mooring-01", validated.lineId)
        self.assertEqual("busan", validated.siteId)
        self.assertEqual("PNC-1", validated.berthId)

    @patch("handlers.piezo.inference_service.run")
    @patch("services.sensor_presence.realtime.push")
    @patch("handlers.piezo.get_repository")
    @patch.dict(os.environ, {"PIEZO_MAX_EVENT_AGE_SECONDS": "0"})
    def test_handler_pushes_raw_reading_before_inference(self, get_repository, push, run) -> None:
        calls: list[str] = []
        get_repository.return_value = self.repo
        push.side_effect = lambda *args, **kwargs: calls.append("reading") or 1
        run.side_effect = lambda *args, **kwargs: calls.append("inference") or {
            "eventId": "evt-piezo-1",
            "riskLevel": "NORMAL",
        }

        result = piezo.handler(raw_reading())

        self.assertEqual("OK", result["status"])
        self.assertEqual(["reading", "inference"], calls)
        message = push.call_args.args[1]
        self.assertEqual("sensor.reading.received", message["type"])
        self.assertEqual("evt-piezo-1", message["data"]["measurement"]["eventId"])
        self.assertTrue(self.repo.get_line("mooring-01").deviceOnline)

    @patch("handlers.piezo.inference_service.run")
    @patch("services.sensor_presence.realtime.push")
    @patch("handlers.piezo.get_repository")
    @patch.dict(os.environ, {"PIEZO_MAX_EVENT_AGE_SECONDS": "0"})
    def test_idle_frequency_publishes_telemetry_without_inference(self, get_repository, push, run) -> None:
        get_repository.return_value = self.repo
        reading = raw_reading(event_id="evt-idle")
        reading["payload"]["freqHz"] = 0.5

        result = piezo.handler(reading)

        self.assertEqual("TELEMETRY_ONLY", result["status"])
        self.assertEqual("BELOW_ACTIVE_FREQUENCY", result["reason"])
        run.assert_not_called()
        self.assertIsNone(self.repo.get_event("evt-idle"))
        # The raw idle reading still reaches the dashboard in realtime.
        message = push.call_args.args[1]
        self.assertEqual("sensor.reading.received", message["type"])
        self.assertEqual(0.5, message["data"]["measurement"]["freqHz"])
        line = self.repo.get_line("mooring-01")
        self.assertTrue(line.deviceOnline)
        self.assertEqual("2026-07-13T09:00:00.000Z", line.lastMeasurementAt)

    @patch("handlers.piezo.inference_service.run")
    @patch("services.sensor_presence.realtime.push")
    @patch("handlers.piezo.get_repository")
    @patch.dict(os.environ, {"PIEZO_MAX_EVENT_AGE_SECONDS": "0"})
    def test_out_of_order_idle_frequency_is_ignored(self, get_repository, push, run) -> None:
        get_repository.return_value = self.repo
        newer = raw_reading(event_id="evt-newer")
        newer["payload"]["freqHz"] = 0.8
        self.assertEqual("TELEMETRY_ONLY", piezo.handler(newer)["status"])
        push.reset_mock()

        older = raw_reading(event_id="evt-older")
        older["payload"]["freqHz"] = 0.5
        older["occurredAt"] = "2026-07-13T08:59:59.000Z"

        result = piezo.handler(older)

        self.assertEqual("IGNORED", result["status"])
        self.assertEqual("OUT_OF_ORDER_READING", result["reason"])
        run.assert_not_called()
        # Presence still updates, but no stale measurement reaches the UI.
        message = push.call_args.args[1]
        self.assertEqual("line.status.updated", message["type"])
        self.assertNotIn("measurement", message["data"])
        line = self.repo.get_line("mooring-01")
        self.assertEqual("2026-07-13T09:00:00.000Z", line.lastMeasurementAt)

    @patch("handlers.piezo.inference_service.run")
    @patch("services.sensor_presence.realtime.push")
    @patch("handlers.piezo.get_repository")
    def test_delayed_frequency_is_ignored_before_inference(self, get_repository, push, run) -> None:
        del push
        get_repository.return_value = self.repo

        result = piezo.handler(raw_reading(event_id="evt-stale"))

        self.assertEqual("IGNORED", result["status"])
        self.assertEqual("STALE_READING", result["reason"])
        run.assert_not_called()

    @patch("handlers.piezo.get_repository")
    def test_handler_rejects_unassigned_sensor(self, get_repository) -> None:
        get_repository.return_value = self.repo

        result = piezo.handler(raw_reading("piezo-unassigned"))

        self.assertEqual("REJECTED", result["status"])
        self.assertEqual("SENSOR_NOT_BOUND", result["error"]["code"])

    @patch("handlers.piezo.get_repository")
    def test_handler_rejects_topic_and_body_identity_mismatch(self, get_repository) -> None:
        get_repository.return_value = self.repo
        reading = raw_reading()
        reading["source"]["deviceId"] = "piezo-other"

        result = piezo.handler(reading)

        self.assertEqual("REJECTED", result["status"])
        self.assertEqual("VALIDATION_ERROR", result["error"]["code"])

    @patch("services.inference_service.realtime.push")
    @patch("services.inference_service.alert_service.dispatch", return_value=None)
    def test_realtime_message_carries_new_event_and_raw_piezo_reading(self, dispatch, push) -> None:
        reading = raw_reading()
        reading["payload"]["freqHz"] = 2.0
        line = self.repo.get_line_by_sensor_id("piezo-01")
        feature_event = piezo_adapter.to_feature_event(reading, line, "piezo-01")
        validated = validation_service.validate_feature_event(feature_event, self.repo)

        sensor_presence.publish_piezo_reading(self.repo, line, feature_event)
        inference_service.run(self.repo, validated)

        message = push.call_args.args[1]
        self.assertEqual("evt-piezo-1", message["data"]["lastEventId"])
        self.assertEqual("2026-07-13T09:00:00.000Z", message["data"]["occurredAt"])
        self.assertEqual(
            {
                "sensorKind": "PIEZO",
                "eventId": "evt-piezo-1",
                "sensorId": "piezo-01",
                "freqHz": 2.0,
                "loadRatio": 0.0857,
            },
            message["data"]["measurement"],
        )
        self.assertIsNone(message["data"]["snapbackZone"])
        self.assertEqual("evt-piezo-1", self.repo.get_line("mooring-01").lastEventId)

    @patch("services.inference_service.realtime.push")
    @patch("services.inference_service.alert_service.dispatch", return_value=None)
    def test_slow_older_inference_cannot_overwrite_newer_measurement(self, dispatch, push) -> None:
        older = raw_reading(event_id="evt-older")
        older["payload"]["freqHz"] = 10.0
        newer = raw_reading(event_id="evt-newer")
        newer["occurredAt"] = "2026-07-13T09:00:01.000Z"
        newer["sentAt"] = "2026-07-13T09:00:01.120Z"
        newer["payload"]["freqHz"] = 12.0

        line = self.repo.get_line_by_sensor_id("piezo-01")
        older_event = piezo_adapter.to_feature_event(older, line, "piezo-01")
        newer_event = piezo_adapter.to_feature_event(newer, line, "piezo-01")
        older_validated = validation_service.validate_feature_event(older_event, self.repo)
        newer_validated = validation_service.validate_feature_event(newer_event, self.repo)

        self.assertIsNotNone(sensor_presence.publish_piezo_reading(self.repo, line, older_event))
        self.assertIsNotNone(sensor_presence.publish_piezo_reading(self.repo, line, newer_event))

        inference_service.run(self.repo, older_validated)
        self.assertFalse(push.call_args.args[1]["data"]["statusCurrent"])
        current = self.repo.get_line("mooring-01")
        self.assertEqual("2026-07-13T09:00:01.000Z", current.lastMeasurementAt)
        self.assertIsNone(current.lastEventId)

        inference_service.run(self.repo, newer_validated)
        self.assertTrue(push.call_args.args[1]["data"]["statusCurrent"])
        self.assertEqual("evt-newer", self.repo.get_line("mooring-01").lastEventId)

    def test_low_frequency_piezo_cannot_remain_caution_from_model(self) -> None:
        prediction = contracts.InferenceResponse(
            riskLevel="CAUTION",
            riskScore=0.64,
            classProbabilities={"NORMAL": 0.2, "CAUTION": 0.7, "DANGER": 0.1},
            modelVersion="ae-port-window-xgb-v1",
            inferenceMs=10,
        )
        reading = raw_reading(event_id="evt-piezo-low")
        reading["payload"]["freqHz"] = 1.0
        event = piezo_adapter.to_feature_event(reading, self.repo.get_line("mooring-01"), "piezo-01")
        validated = validation_service.validate_feature_event(event, self.repo)

        result = inference_service._apply_piezo_frequency_policy(validated, prediction)

        self.assertEqual("NORMAL", result.riskLevel)
        self.assertEqual(0.0, result.riskScore)
        self.assertEqual(1.0, result.classProbabilities["NORMAL"])
        self.assertIn("piezo-frequency-policy-v2", result.modelVersion)

    def test_frequency_bands_map_to_demo_severity(self) -> None:
        line = self.repo.get_line("mooring-01")
        for freq_hz, expected in ((1.0, "NORMAL"), (2.0, "NORMAL"), (3.0, "CAUTION"),
                                  (5.0, "CAUTION"), (6.0, "DANGER"), (9.0, "DANGER")):
            prediction = contracts.InferenceResponse(
                riskLevel="NORMAL",
                riskScore=0.1,
                classProbabilities={"NORMAL": 1.0, "CAUTION": 0.0, "DANGER": 0.0},
                modelVersion="ae-port-window-xgb-v1",
                inferenceMs=10,
            )
            reading = raw_reading(event_id=f"evt-band-{freq_hz}")
            reading["payload"]["freqHz"] = freq_hz
            event = piezo_adapter.to_feature_event(reading, line, "piezo-01")
            validated = validation_service.validate_feature_event(event, self.repo)

            result = inference_service._apply_piezo_frequency_policy(validated, prediction)

            self.assertEqual(expected, result.riskLevel, f"freqHz={freq_hz}")


if __name__ == "__main__":
    unittest.main()
