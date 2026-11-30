"""Wire contracts crossing service boundaries.

These mirror docs/packages/contracts:
- IoT -> Backend:        ae-feature-event.v2  (line-eye piezo identity + features)
- Backend (internal):    ValidatedFeatureEvent
- Backend -> ML:         inference-request.v2 (window model input)
- ML -> Backend:         inference-response.v1
- Backend -> Frontend:   ws-risk-message.v1
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

SCHEMA_VERSION = "1.0.0"

# ML model input feature order / names are fixed by the ML team.
MODEL_INPUT_FIELDS = (
    "peakAmplitude",
    "energy",
    "dominantFrequencyHz",
    "riseTimeMs",
    "durationMs",
    "tensionEstimateKn",
    "temperatureC",
    "humidityPct",
)


@dataclass
class ValidatedFeatureEvent:
    """Internal payload produced by the ingestion Lambda after validation."""

    eventId: str
    traceId: str
    siteId: str
    berthId: str
    lineId: str
    occurredAt: str
    features: dict
    context: dict


def build_inference_request(
    evt: ValidatedFeatureEvent, request_id: str, model_input: Optional[dict] = None
) -> dict:
    """Assemble the Backend -> SageMaker request (inference-request.v2).

    ``model_input`` overrides the feature set sent to the model — the port
    window model passes its pre-assembled window vector here. When omitted
    (legacy per-event models) the scalar fields in ``MODEL_INPUT_FIELDS`` are
    pulled from ``features``/``context``.
    """
    if model_input is None:
        src = {**evt.features, **evt.context}
        model_input = {f: src[f] for f in MODEL_INPUT_FIELDS if f in src}
    return {
        "schemaVersion": SCHEMA_VERSION,
        "requestId": request_id,
        "traceId": evt.traceId,
        "eventId": evt.eventId,
        "modelInput": model_input,
    }


@dataclass
class InferenceResponse:
    """ML -> Backend response (inference-response.v1)."""

    riskLevel: str
    riskScore: float
    classProbabilities: dict
    modelVersion: str
    inferenceMs: float
    requestId: str = ""
    traceId: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> "InferenceResponse":
        return cls(
            riskLevel=d["riskLevel"],
            riskScore=d["riskScore"],
            classProbabilities=d["classProbabilities"],
            modelVersion=d["modelVersion"],
            inferenceMs=d.get("inferenceMs", 0),
            requestId=d.get("requestId", ""),
            traceId=d.get("traceId", ""),
        )


# --- WebSocket message (ws-risk-message.v1) ----------------------------------
WS_LINE_STATUS_UPDATED = "line.status.updated"
WS_SENSOR_READING_RECEIVED = "sensor.reading.received"
WS_RISK_CAUTION = "risk.caution.detected"
WS_RISK_DANGER = "risk.danger.detected"
WS_SNAPBACK_ZONE_UPDATED = "snapback.zone.updated"
WS_ALERT_SENT = "alert.sent"
WS_DEVICE_OFFLINE = "device.offline"
WS_TENSION_READING_RECEIVED = "tension.reading.received"


def build_ws_message(msg_type: str, trace_id: str, data: dict, sent_at: str) -> dict:
    """Assemble a WebSocket message envelope (ws-risk-message.v1)."""
    return {
        "type": msg_type,
        "version": SCHEMA_VERSION,
        "traceId": trace_id,
        "sentAt": sent_at,
        "data": data,
    }
