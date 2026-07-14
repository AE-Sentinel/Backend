from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from common.errors import AppError
from handlers import rest_api
from repositories.app_repository import InMemoryAppRepository
from services import command_service, query_service, validation_service


def feature_event(line_id: str, device_id: str, event_id: str = "evt-test-1") -> dict:
    return {
        "schemaVersion": "1.0.0",
        "eventType": "ae.feature.detected",
        "eventId": event_id,
        "traceId": f"trc-{event_id}",
        "occurredAt": "2026-07-13T09:00:00.000Z",
        "sentAt": "2026-07-13T09:00:00.100Z",
        "source": {
            "account": "iot",
            "service": "esp32-piezo",
            "deviceId": device_id,
        },
        "payload": {
            "siteId": "busan",
            "berthId": "PNC-1",
            "lineId": line_id,
            "features": {
                "amplitudeDbAe": 80.0,
                "freqLowKhz": 20.0,
                "freqHighKhz": 160.0,
                "durationMs": 2.0,
                "hitCount": 10,
                "snrDb": 25.0,
                "signalType": "Medium amplitude",
            },
            "context": {
                "ambientNoiseDb": 40.0,
                "rainMmh": 0.0,
                "windMps": 2.0,
                "craneActive": 0,
            },
        },
    }


class LineSensorBindingTest(unittest.TestCase):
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

    def create_line(self, line_id: str, **extra) -> dict:
        return command_service.create_line(
            self.repo,
            {
                "lineId": line_id,
                "siteId": "busan",
                "berthId": "PNC-1",
                "bollardId": "bollard-01",
                **extra,
            },
        )

    def test_bollard_accepts_pending_line_without_owning_a_sensor(self) -> None:
        line = self.create_line("mooring-01")
        self.assertEqual("PENDING", line["sensorMode"])
        self.assertFalse(line["deviceOnline"])
        self.assertNotIn("sensorId", line)
        self.assertNotIn("sensorMode", self.repo.get_bollard("bollard-01").to_dict())

    def test_sensor_is_exclusive_to_one_line(self) -> None:
        self.create_line("mooring-01")
        self.create_line("mooring-02")
        bound = command_service.provision_line_sensor(
            self.repo,
            "mooring-01",
            {"sensorMode": "DEVICE", "sensorId": "piezo-01"},
        )
        self.assertEqual("piezo-01", bound["sensorId"])
        self.assertFalse(bound["deviceOnline"])

        with self.assertRaises(AppError) as raised:
            command_service.provision_line_sensor(
                self.repo,
                "mooring-02",
                {"sensorMode": "DEVICE", "sensorId": "PIEZO-01"},
            )
        self.assertEqual("SENSOR_IN_USE", raised.exception.code)

    def test_rest_route_provisions_sensor_on_line(self) -> None:
        self.create_line("mooring-01")
        result = rest_api._route(
            {
                "requestContext": {"http": {"method": "POST"}},
                "rawPath": "/v1/lines/mooring-01/sensor",
                "body": json.dumps(
                    {"sensorMode": "DEVICE", "sensorId": "piezo-01"}
                ),
            },
            self.repo,
        )
        self.assertEqual("DEVICE", result["sensorMode"])
        self.assertEqual("piezo-01", result["sensorId"])

    @patch("services.query_service.iot_client.list_piezo_sensors")
    def test_inventory_reports_line_owner(self, list_sensors) -> None:
        self.create_line(
            "mooring-01",
            sensorMode="DEVICE",
            sensorId="piezo-01",
        )
        list_sensors.return_value = [
            {
                "sensorId": "piezo-01",
                "thingName": "piezo-01",
                "displayName": "Piezo 01",
                "sensorKind": "PIEZO",
                "source": "AWS_IOT_CORE",
                "registrationStatus": "REGISTERED",
                "connectivityStatus": "UNKNOWN",
            }
        ]
        sensor = query_service.list_sensors(self.repo)[0]
        self.assertFalse(sensor["available"])
        self.assertEqual("mooring-01", sensor["assignedLineId"])
        self.assertEqual("bollard-01", sensor["assignedBollardId"])

    @patch("services.query_service.iot_client.list_piezo_sensors")
    def test_inventory_uses_backend_presence_after_first_seen(self, list_sensors) -> None:
        self.create_line(
            "mooring-01",
            sensorMode="DEVICE",
            sensorId="piezo-01",
        )
        line = self.repo.get_line("mooring-01")
        line.deviceOnline = True
        line.lastSeenAt = "2026-07-13T09:00:00.000Z"
        self.repo.upsert_line_status(line)
        list_sensors.return_value = [
            {
                "sensorId": "piezo-01",
                "thingName": "piezo-01",
                "displayName": "Piezo 01",
                "sensorKind": "PIEZO",
                "source": "AWS_IOT_CORE",
                "registrationStatus": "REGISTERED",
                "connectivityStatus": "UNKNOWN",
                "lastConnectedAt": None,
            }
        ]

        sensor = query_service.list_sensors(self.repo)[0]

        self.assertEqual("CONNECTED", sensor["connectivityStatus"])
        self.assertEqual("2026-07-13T09:00:00.000Z", sensor["lastSeenAt"])

    def test_ingestion_accepts_only_the_sensor_bound_to_the_line(self) -> None:
        self.create_line(
            "mooring-01",
            sensorMode="DEVICE",
            sensorId="piezo-01",
        )
        valid = validation_service.validate_feature_event(
            feature_event("mooring-01", "piezo-01"),
            self.repo,
        )
        self.assertEqual("mooring-01", valid.lineId)

        with self.assertRaises(AppError) as raised:
            validation_service.validate_feature_event(
                feature_event("mooring-01", "piezo-other", "evt-test-2"),
                self.repo,
            )
        self.assertEqual("SENSOR_LINE_MISMATCH", raised.exception.code)

    def test_ingestion_rejects_pending_line(self) -> None:
        self.create_line("mooring-01")
        with self.assertRaises(AppError) as raised:
            validation_service.validate_feature_event(
                feature_event("mooring-01", "piezo-01"),
                self.repo,
            )
        self.assertEqual("LINE_SENSOR_NOT_BOUND", raised.exception.code)

    def test_ingestion_requires_sensor_identity_in_source(self) -> None:
        self.create_line(
            "mooring-01",
            sensorMode="DEVICE",
            sensorId="piezo-01",
        )
        event = feature_event("mooring-01", "piezo-01")
        del event["source"]["deviceId"]
        with self.assertRaises(AppError) as raised:
            validation_service.validate_feature_event(event, self.repo)
        self.assertEqual("VALIDATION_ERROR", raised.exception.code)


if __name__ == "__main__":
    unittest.main()
