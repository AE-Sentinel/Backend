"""Ingestion validation (the Ingestion Lambda's core responsibility).

Validates an incoming ae.feature.detected event against the envelope + payload
contract, checks numeric ranges, and enforces eventId-based idempotency. On
success it produces a ValidatedFeatureEvent for the orchestrator.
"""
from __future__ import annotations

from typing import Any

from common.errors import (
    AppError,
    DUPLICATE_EVENT,
    LINE_NOT_FOUND,
    LINE_SENSOR_NOT_BOUND,
    SENSOR_LINE_MISMATCH,
    VALIDATION_ERROR,
)
from models import records
from models.contracts import SCHEMA_VERSION, ValidatedFeatureEvent

REQUIRED_ENVELOPE = (
    "schemaVersion",
    "eventType",
    "eventId",
    "traceId",
    "source",
    "occurredAt",
    "sentAt",
    "payload",
)
REQUIRED_PAYLOAD = ("siteId", "berthId", "lineId", "features", "context")
# ae-feature-event.v2 — port-domain contact AE per-event schema.
REQUIRED_FEATURES = (
    "amplitudeDbAe",
    "freqLowKhz",
    "freqHighKhz",
    "durationMs",
    "hitCount",
    "snrDb",
    "signalType",
)
REQUIRED_CONTEXT = ("ambientNoiseDb", "rainMmh", "windMps", "craneActive")
VALID_SIGNAL_TYPES = (
    "Low amplitude",
    "Low to high frequency",
    "Medium amplitude",
    "High amplitude",
)


def _require(container: dict, keys: tuple, where: str) -> None:
    missing = [k for k in keys if k not in container or container[k] is None]
    if missing:
        raise AppError(VALIDATION_ERROR, f"missing required field(s) in {where}: {', '.join(missing)}")


def _num(container: dict, key: str, where: str, *, minimum=None, maximum=None) -> float:
    value = container[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AppError(VALIDATION_ERROR, f"{where}.{key} must be a number")
    if minimum is not None and value < minimum:
        raise AppError(VALIDATION_ERROR, f"{where}.{key} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise AppError(VALIDATION_ERROR, f"{where}.{key} must be <= {maximum}")
    return float(value)


def validate_feature_event(raw: Any, repo) -> ValidatedFeatureEvent:
    """Validate a raw ae.feature.detected envelope. Raises AppError on failure."""
    if not isinstance(raw, dict):
        raise AppError(VALIDATION_ERROR, "event must be a JSON object")

    _require(raw, REQUIRED_ENVELOPE, "envelope")

    if raw["schemaVersion"] != SCHEMA_VERSION:
        raise AppError(
            VALIDATION_ERROR,
            f"unsupported schemaVersion {raw['schemaVersion']!r}, expected {SCHEMA_VERSION}",
        )
    if raw["eventType"] != "ae.feature.detected":
        raise AppError(VALIDATION_ERROR, f"unexpected eventType {raw['eventType']!r}")

    event_id = raw["eventId"]
    if repo.is_duplicate(event_id):
        raise AppError(DUPLICATE_EVENT, f"eventId {event_id} already processed", 409)

    payload = raw["payload"]
    if not isinstance(payload, dict):
        raise AppError(VALIDATION_ERROR, "payload must be an object")
    _require(payload, REQUIRED_PAYLOAD, "payload")

    # A physical sensor is owned by exactly one mooring line.  Reject unknown,
    # unprovisioned or spoofed lineId/deviceId combinations before inference so
    # one rope's vibration can never update another rope's risk state.
    line = repo.get_line(payload["lineId"])
    if line is None:
        raise AppError(
            LINE_NOT_FOUND,
            f"lineId {payload['lineId']} is not registered; create the mooring "
            f"line and bind its piezo sensor before publishing readings",
            404,
        )
    source = raw["source"]
    if not isinstance(source, dict):
        raise AppError(VALIDATION_ERROR, "source must be an object")
    _require(source, ("account", "service", "deviceId"), "source")
    device_id = (source.get("deviceId") or "").strip()
    if line.sensorMode == records.SENSOR_PENDING:
        raise AppError(
            LINE_SENSOR_NOT_BOUND,
            f"line {line.lineId} has no piezo sensor bound",
            409,
        )
    if line.sensorMode == records.SENSOR_DEVICE:
        if not device_id or device_id.lower() != (line.sensorId or "").strip().lower():
            raise AppError(
                SENSOR_LINE_MISMATCH,
                f"deviceId {device_id or '(missing)'} is not bound to line "
                f"{line.lineId}; expected {line.sensorId}",
                409,
            )

    features = payload["features"]
    context = payload["context"]
    if not isinstance(features, dict) or not isinstance(context, dict):
        raise AppError(VALIDATION_ERROR, "features and context must be objects")

    _require(features, REQUIRED_FEATURES, "features")
    _require(context, REQUIRED_CONTEXT, "context")

    # Range checks (mirror the JSON Schema constraints).
    for key in ("amplitudeDbAe", "freqLowKhz", "freqHighKhz", "durationMs", "hitCount", "snrDb"):
        _num(features, key, "features", minimum=0)
    if features["signalType"] not in VALID_SIGNAL_TYPES:
        raise AppError(
            VALIDATION_ERROR,
            f"features.signalType must be one of {', '.join(VALID_SIGNAL_TYPES)}",
        )
    _num(context, "ambientNoiseDb", "context", minimum=0)
    _num(context, "rainMmh", "context", minimum=0)
    _num(context, "windMps", "context", minimum=0)
    _num(context, "craneActive", "context", minimum=0, maximum=1)

    validated = ValidatedFeatureEvent(
        eventId=event_id,
        traceId=raw["traceId"],
        siteId=payload["siteId"],
        berthId=payload["berthId"],
        lineId=payload["lineId"],
        occurredAt=raw["occurredAt"],
        features=features,
        context=context,
    )

    repo.mark_seen(event_id)
    return validated
