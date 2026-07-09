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
    candidate = os.path.join(
        _repo_root(), "ml", "training-pipeline", "artifacts", "port-latest", "model_artifact.json"
    )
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

# ae-feature-event.v2 per-event presets (calm 저진폭 → 파단 임박 고진폭 다중충격).
_PRESETS = {
    "calm": dict(signalType="Low amplitude", amplitudeDbAe=52.0, freqLowKhz=20.0,
                 freqHighKhz=40.0, durationMs=0.8, hitCount=1, snrDb=15.0),
    "danger": dict(signalType="High amplitude", amplitudeDbAe=92.0, freqLowKhz=20.0,
                   freqHighKhz=185.0, durationMs=4.5, hitCount=32, snrDb=42.0),
}


def _envelope(event_id: str, line_id: str, minute: float, preset: str) -> dict:
    f = dict(_PRESETS[preset])
    base = 7 * 3600  # 07:00:00 in seconds
    secs = base + minute * 60
    hh, rem = divmod(int(secs), 3600)
    mm, ss = divmod(rem, 60)
    occurred = f"2026-07-07T{hh:02d}:{mm:02d}:{ss:02d}.000Z"
    return {
        "schemaVersion": "1.0.0",
        "eventType": "ae.feature.detected",
        "eventId": event_id,
        "traceId": f"trc-{event_id}",
        "source": {"account": "iot", "service": "iot-rule", "deviceId": "esp32-01"},
        "occurredAt": occurred,
        "payload": {
            "siteId": "yard-a", "berthId": "berth-01", "lineId": line_id,
            "features": f,
            "context": {"ambientNoiseDb": 36.0, "rainMmh": 0.0, "windMps": 4.0,
                        "craneActive": 0, "ropeMblKn": 700.0},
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
    line = "mooring-03"
    # A single line's event stream: calm 저진폭 다수 → 파단 임박 고진폭 다중충격.
    # The window model warms up, then escalates NORMAL → CAUTION → DANGER.
    plan = ["calm"] * 6 + ["danger"] * 8
    last = None
    for i, preset in enumerate(plan):
        res = ingest.handler(_envelope(f"evt-demo-{i:02d}", line, minute=i * 2.0, preset=preset))
        out = res.get("result", {})
        level = out.get("riskLevel", "-")
        tag = "(warming-up)" if out.get("modelVersion") == "warming-up" else ""
        if level != last:
            _show(
                f"INGEST #{i} [{preset}] → {level} {tag}",
                {k: out.get(k) for k in ("riskLevel", "riskScore", "modelVersion", "alertSent", "snapbackZone")},
            )
            last = level

    # Duplicate delivery is rejected.
    _show(
        "INGEST duplicate event (should be REJECTED)",
        ingest.handler(_envelope("evt-demo-00", line, minute=0.0, preset="calm")),
    )

    _show("GET /v1/lines", _rest("GET", "/v1/lines"))
    _show("GET /v1/lines/mooring-03", _rest("GET", f"/v1/lines/{line}"))
    _show("GET /v1/events", _rest("GET", "/v1/events"))
    _show("GET /v1/dashboard/summary", _rest("GET", "/v1/dashboard/summary"))
    _show("POST /v1/alerts/test", _rest("POST", "/v1/alerts/test", {"lineId": line}))


if __name__ == "__main__":
    main()
