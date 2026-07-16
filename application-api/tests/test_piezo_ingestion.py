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
    def test_zero_hz_flows_as_idle_telemetry(self, get_repository, push, run) -> None:
        get_repository.return_value = self.repo
        reading = raw_reading(event_id="evt-zero")
        reading["payload"]["freqHz"] = 0.0

        result = piezo.handler(reading)

        self.assertEqual("TELEMETRY_ONLY", result["status"])
        self.assertEqual("BELOW_ACTIVE_FREQUENCY", result["reason"])
        run.assert_not_called()
        message = push.call_args.args[1]
        self.assertEqual("sensor.reading.received", message["type"])
        self.assertEqual(0.0, message["data"]["measurement"]["freqHz"])
        self.assertTrue(self.repo.get_line("mooring-01").deviceOnline)

    @patch("handlers.piezo.inference_service.run")
    @patch("services.sensor_presence.realtime.push")
    @patch("handlers.piezo.get_repository")
    @patch.dict(os.environ, {"PIEZO_MAX_EVENT_AGE_SECONDS": "0"})
    def test_idle_reading_returns_stale_caution_to_normal(self, get_repository, push, run) -> None:
        """A rope reading idle carries no load: an old CAUTION/DANGER must not
        stay on the dashboard while live telemetry shows 0 Hz."""
        get_repository.return_value = self.repo
        line = self.repo.get_line("mooring-01")
        line.riskLevel = "CAUTION"
        line.riskScore = 0.69
        line.statusMeasurementAt = "2026-07-13T08:59:00.000Z"
        self.repo.upsert_line_status(line)

        reading = raw_reading(event_id="evt-idle-clear")
        reading["payload"]["freqHz"] = 0.0

        result = piezo.handler(reading)

        self.assertEqual("TELEMETRY_ONLY", result["status"])
        run.assert_not_called()
        current = self.repo.get_line("mooring-01")
        self.assertEqual("NORMAL", current.riskLevel)
        self.assertEqual(0.0, current.riskScore)
        types = [call.args[1]["type"] for call in push.call_args_list]
        self.assertIn("line.status.updated", types)
        # The raw reading push still follows so live Hz keeps updating.
        self.assertEqual("sensor.reading.received", push.call_args.args[1]["type"])

    @patch("handlers.piezo.get_repository")
    def test_negative_frequency_is_rejected(self, get_repository) -> None:
        get_repository.return_value = self.repo
        reading = raw_reading(event_id="evt-neg")
        reading["payload"]["freqHz"] = -1.0

        result = piezo.handler(reading)

        self.assertEqual("REJECTED", result["status"])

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

    def _two_readings(self, older_hz: float, newer_hz: float):
        older = raw_reading(event_id="evt-older")
        older["payload"]["freqHz"] = older_hz
        newer = raw_reading(event_id="evt-newer")
        newer["occurredAt"] = "2026-07-13T09:00:01.000Z"
        newer["sentAt"] = "2026-07-13T09:00:01.120Z"
        newer["payload"]["freqHz"] = newer_hz

        line = self.repo.get_line_by_sensor_id("piezo-01")
        older_event = piezo_adapter.to_feature_event(older, line, "piezo-01")
        newer_event = piezo_adapter.to_feature_event(newer, line, "piezo-01")
        older_validated = validation_service.validate_feature_event(older_event, self.repo)
        newer_validated = validation_service.validate_feature_event(newer_event, self.repo)
        self.assertIsNotNone(sensor_presence.publish_piezo_reading(self.repo, line, older_event))
        self.assertIsNotNone(sensor_presence.publish_piezo_reading(self.repo, line, newer_event))
        return older_validated, newer_validated

    @patch("services.inference_service.realtime.push")
    @patch("services.inference_service.alert_service.dispatch", return_value=None)
    def test_streaming_results_advance_status_despite_newer_measurements(self, dispatch, push) -> None:
        """Continuous stream: a result lagging newer raw readings must still
        advance the status (the dashboard froze at DANGER without this)."""
        older_validated, newer_validated = self._two_readings(7.0, 1.0)

        # The 7 Hz result lands while the 1 Hz reading is already the newest
        # measurement — it still owns the status until the 1 Hz result lands.
        inference_service.run(self.repo, older_validated)
        self.assertTrue(push.call_args.args[1]["data"]["statusCurrent"])
        self.assertEqual("DANGER", self.repo.get_line("mooring-01").riskLevel)

        inference_service.run(self.repo, newer_validated)
        self.assertTrue(push.call_args.args[1]["data"]["statusCurrent"])
        current = self.repo.get_line("mooring-01")
        self.assertEqual("NORMAL", current.riskLevel)
        self.assertEqual("evt-newer", current.lastEventId)

    @patch("services.inference_service.realtime.push")
    @patch("services.inference_service.alert_service.dispatch", return_value=None)
    def test_slow_older_inference_cannot_roll_back_newer_status(self, dispatch, push) -> None:
        """Reversed completion order: the older result must not overwrite the
        newer measurement's already-applied status."""
        older_validated, newer_validated = self._two_readings(7.0, 1.0)

        inference_service.run(self.repo, newer_validated)
        self.assertTrue(push.call_args.args[1]["data"]["statusCurrent"])
        self.assertEqual("NORMAL", self.repo.get_line("mooring-01").riskLevel)

        inference_service.run(self.repo, older_validated)
        self.assertFalse(push.call_args.args[1]["data"]["statusCurrent"])
        current = self.repo.get_line("mooring-01")
        self.assertEqual("NORMAL", current.riskLevel)
        self.assertEqual("evt-newer", current.lastEventId)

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
        self.assertGreater(result.classProbabilities["NORMAL"], 0.95)
        self.assertIn("piezo-frequency-policy-v3", result.modelVersion)

    def test_band_probabilities_are_graded_not_one_hot(self) -> None:
        """3.5 Hz sits near the NORMAL/CAUTION cut: probabilities must express
        boundary proximity instead of a flat 100%/0%/0%."""
        prediction = contracts.InferenceResponse(
            riskLevel="NORMAL",
            riskScore=0.1,
            classProbabilities={"NORMAL": 1.0, "CAUTION": 0.0, "DANGER": 0.0},
            modelVersion="ae-port-window-xgb-v1",
            inferenceMs=10,
        )
        reading = raw_reading(event_id="evt-graded")
        reading["payload"]["freqHz"] = 3.5
        line = self.repo.get_line("mooring-01")
        event = piezo_adapter.to_feature_event(reading, line, "piezo-01")
        validated = validation_service.validate_feature_event(event, self.repo)

        result = inference_service._apply_piezo_frequency_policy(validated, prediction, self.repo)

        probs = result.classProbabilities
        self.assertEqual("CAUTION", result.riskLevel)
        self.assertGreater(probs["CAUTION"], probs["NORMAL"])
        self.assertGreater(probs["NORMAL"], 0.01)   # 경계 근접이 수치로 드러남
        self.assertLess(probs["CAUTION"], 1.0)
        self.assertAlmostEqual(1.0, sum(probs.values()), places=2)

    def test_operator_band_settings_override_severity_cuts(self) -> None:
        command_service.update_piezo_bands(
            self.repo, {"minActiveHz": 1.0, "normalMaxHz": 2.0, "cautionMaxHz": 4.0}
        )
        line = self.repo.get_line("mooring-01")
        for freq_hz, expected in ((1.5, "NORMAL"), (2.5, "CAUTION"), (5.0, "DANGER")):
            prediction = contracts.InferenceResponse(
                riskLevel="NORMAL",
                riskScore=0.1,
                classProbabilities={"NORMAL": 1.0, "CAUTION": 0.0, "DANGER": 0.0},
                modelVersion="ae-port-window-xgb-v1",
                inferenceMs=10,
            )
            reading = raw_reading(event_id=f"evt-tuned-{freq_hz}")
            reading["payload"]["freqHz"] = freq_hz
            event = piezo_adapter.to_feature_event(reading, line, "piezo-01")
            validated = validation_service.validate_feature_event(event, self.repo)

            result = inference_service._apply_piezo_frequency_policy(validated, prediction, self.repo)

            self.assertEqual(expected, result.riskLevel, f"freqHz={freq_hz}")

    def test_band_settings_reject_inverted_ranges(self) -> None:
        from common.errors import AppError

        with self.assertRaises(AppError):
            command_service.update_piezo_bands(
                self.repo, {"normalMaxHz": 6.0, "cautionMaxHz": 3.0}
            )

    @patch("handlers.piezo.inference_service.run")
    @patch("services.sensor_presence.realtime.push")
    @patch("handlers.piezo.get_repository")
    @patch.dict(os.environ, {"PIEZO_MAX_EVENT_AGE_SECONDS": "0"})
    def test_band_settings_raise_active_floor(self, get_repository, push, run) -> None:
        get_repository.return_value = self.repo
        command_service.update_piezo_bands(self.repo, {"minActiveHz": 2.0})
        reading = raw_reading(event_id="evt-floor")
        reading["payload"]["freqHz"] = 1.5

        result = piezo.handler(reading)

        self.assertEqual("TELEMETRY_ONLY", result["status"])
        run.assert_not_called()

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
