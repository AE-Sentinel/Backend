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

from handlers import ingest, rest_api  # noqa: E402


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
    normal_features = {
        "rms": 0.05, "peakAmplitude": 0.2, "energy": 3.0,
        "dominantFrequencyHz": 1500, "riseTimeMs": 12.0, "durationMs": 30.0,
    }
    danger_features = {
        "rms": 0.42, "peakAmplitude": 0.9, "energy": 28.0,
        "dominantFrequencyHz": 6000, "riseTimeMs": 4.0, "durationMs": 60.0,
    }
    normal_ctx = {"materialType": "synthetic-rope", "tensionEstimateKn": 60,
                  "temperatureC": 26.1, "humidityPct": 78}
    danger_ctx = {"materialType": "synthetic-rope", "tensionEstimateKn": 220,
                  "temperatureC": 26.1, "humidityPct": 78}

    _show(
        "INGEST normal event (mooring-01)",
        ingest.handler(_envelope("evt-demo-normal", "mooring-01", normal_features, normal_ctx)),
    )
    danger_result = ingest.handler(
        _envelope("evt-demo-danger", "mooring-03", danger_features, danger_ctx)
    )
    _show("INGEST danger event (mooring-03)", danger_result)

    # Duplicate delivery is rejected.
    _show(
        "INGEST duplicate danger event (should be REJECTED)",
        ingest.handler(_envelope("evt-demo-danger", "mooring-03", danger_features, danger_ctx)),
    )

    _show("GET /v1/lines", _rest("GET", "/v1/lines"))
    _show("GET /v1/lines/mooring-03", _rest("GET", "/v1/lines/mooring-03"))
    _show("GET /v1/events", _rest("GET", "/v1/events"))
    _show("GET /v1/dashboard/summary", _rest("GET", "/v1/dashboard/summary"))
    _show("POST /v1/alerts/test", _rest("POST", "/v1/alerts/test", {"lineId": "mooring-02"}))
    _show("POST /v1/events/evt-demo-danger/ack", _rest("POST", "/v1/events/evt-demo-danger/ack"))


if __name__ == "__main__":
    main()
