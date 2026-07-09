"""Local end-to-end demo of the Application Backend (no AWS required).

Runs the full ingestion pipeline against synthetic AE feature events and then
exercises the REST routes, using the in-memory repository and mock clients.

Usage:
    python backend/application-api/scripts/local_demo.py
"""
from __future__ import annotations

import json
import os
import sys

# Make ``src`` importable when run directly.
_SRC = os.path.join(os.path.dirname(__file__), "..", "src")
sys.path.insert(0, os.path.abspath(_SRC))


def _repo_root() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.abspath(os.path.join(here, "..", "..", ".."))


def _default_local_artifact() -> str | None:
    candidate = os.path.join(_repo_root(), "ml", "training-pipeline", "artifacts", "latest", "model_artifact.json")
    return candidate if os.path.isfile(candidate) else None


if "LOCAL_ML_MODEL_PATH" not in os.environ:
    default_artifact = _default_local_artifact()
    if default_artifact:
        os.environ["LOCAL_ML_MODEL_PATH"] = default_artifact

for name in (
    "LINES_TABLE",
    "EVENTS_TABLE",
    "ALERTS_TABLE",
    "CONNECTIONS_TABLE",
    "VESSELS_TABLE",
    "BOLLARDS_TABLE",
    "SAGEMAKER_ENDPOINT",
    "SAGEMAKER_ASSUME_ROLE_ARN",
    "SNS_TOPIC_ARN",
    "BEDROCK_MODEL_ID",
    "WEBSOCKET_ENDPOINT",
):
    os.environ[name] = ""


from handlers import ingest, rest_api  # noqa: E402
from services import demo_scenario_service  # noqa: E402


def _envelope(event_id: str, line_id: str, features: dict, context: dict) -> dict:
    return {
        "schemaVersion": "1.0.0",
        "eventType": "ae.feature.detected",
        "eventId": event_id,
        "traceId": f"trc-{event_id}",
        "source": {"account": "iot", "service": "iot-rule", "deviceId": "esp32-01"},
        "occurredAt": "2026-07-07T07:00:00.000Z",
        "sentAt": "2026-07-07T07:00:00.120Z",
        "payload": {
            "siteId": "yard-a",
            "berthId": "berth-01",
            "lineId": line_id,
            "windowMs": 500,
            "sampleRateHz": 20000,
            "sequenceNo": 4182,
            "features": features,
            "context": context,
        },
    }


def _rest(method: str, path: str, body: dict | None = None) -> dict:
    event = {"httpMethod": method, "path": path}
    if body is not None:
        event["body"] = json.dumps(body)
    resp = rest_api.handler(event)
    return json.loads(resp["body"])


def _show(title: str, obj) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main() -> None:
    scenarios = demo_scenario_service.build_demo_catalog()
    normal = scenarios["normal"]
    caution = scenarios["caution"]
    danger = scenarios["danger"]

    _show("DEMO scenario catalog", scenarios)

    _show(
        "INGEST normal event (mooring-01)",
        ingest.handler(_envelope("evt-demo-normal", "mooring-01", normal["features"], normal["context"])),
    )
    _show(
        "INGEST caution event (mooring-02)",
        ingest.handler(_envelope("evt-demo-caution", "mooring-02", caution["features"], caution["context"])),
    )
    danger_result_1 = ingest.handler(
        _envelope("evt-demo-danger-1", "mooring-03", danger["features"], danger["context"])
    )
    _show("INGEST danger event #1 (mooring-03)", danger_result_1)
    danger_result_2 = ingest.handler(
        _envelope("evt-demo-danger-2", "mooring-03", danger["features"], danger["context"])
    )
    _show("INGEST danger event #2 (mooring-03)", danger_result_2)

    # Duplicate delivery is rejected.
    _show(
        "INGEST duplicate danger event (should be REJECTED)",
        ingest.handler(_envelope("evt-demo-danger-2", "mooring-03", danger["features"], danger["context"])),
    )

    _show("GET /v1/lines", _rest("GET", "/v1/lines"))
    _show("GET /v1/lines/mooring-03", _rest("GET", "/v1/lines/mooring-03"))
    _show("GET /v1/events", _rest("GET", "/v1/events"))
    _show("GET /v1/dashboard/summary", _rest("GET", "/v1/dashboard/summary"))
    _show("POST /v1/alerts/test", _rest("POST", "/v1/alerts/test", {"lineId": "mooring-02"}))
    _show("POST /v1/events/evt-demo-danger-2/ack", _rest("POST", "/v1/events/evt-demo-danger-2/ack"))


if __name__ == "__main__":
    main()
