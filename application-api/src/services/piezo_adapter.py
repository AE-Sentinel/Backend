"""Piezo (frequency-only) → ae-feature-event.v2 adapter.

The field hardware is a piezoelectric sensor clamped to the mooring line that
reports ONLY the line's dominant structural vibration frequency (Hz) — it does
not measure AE amplitude/energy/hits. A moored line behaves like a taut cable:
its fundamental natural frequency ``f`` satisfies ``T ∝ f²`` (T = μ·(2·L·f)²),
so a rising vibration frequency means rising tension. We map the measured
frequency to a normalised load ratio ``ρ ∈ [0,1]`` between a slack baseline and
a near-MBL critical frequency, then synthesise the AE feature vector the
deployed port-window model consumes. The raw frequency and ρ are preserved in
``context`` (``structuralFreqHz``, ``loadRatio``, ``sensorKind=piezo``) so the
dashboard can show the actual measurement.

The mapping is a documented PoC bridge: it lets frequency-only hardware drive
the existing model + SNS + WebSocket + UI unchanged. FREQ_SLACK_HZ / FREQ_CRIT_HZ
are tunable per deployment via env (a per-line calibration would be the next
step once field baselines are known).
"""
from __future__ import annotations

import os

from common.ids import new_event_id, new_trace_id, utcnow_iso
from models.contracts import SCHEMA_VERSION

# Tunable calibration: slack baseline vs. near-MBL critical natural frequency.
FREQ_SLACK_HZ = float(os.getenv("PIEZO_FREQ_SLACK_HZ", "8.0"))
FREQ_CRIT_HZ = float(os.getenv("PIEZO_FREQ_CRIT_HZ", "32.0"))


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def load_ratio(freq_hz: float) -> float:
    """Normalised tension/load ratio from the vibration frequency (T ∝ f²)."""
    lo2, hi2 = FREQ_SLACK_HZ ** 2, FREQ_CRIT_HZ ** 2
    if hi2 <= lo2:
        return 0.0
    return _clamp((freq_hz ** 2 - lo2) / (hi2 - lo2), 0.0, 1.0)


def _signal_type(rho: float) -> str:
    if rho >= 0.66:
        return "High amplitude"
    if rho >= 0.33:
        return "Medium amplitude"
    return "Low amplitude"


def to_feature_event(reading: dict) -> dict:
    """Convert a piezo frequency reading into an ae.feature.detected v2 envelope.

    Expected reading (minimal):
      { eventId?, traceId?, occurredAt?, source?,
        payload: { siteId, berthId, lineId, freqHz,
                   ambientNoiseDb?, rainMmh?, windMps?, craneActive? } }
    """
    if not isinstance(reading, dict):
        raise ValueError("piezo reading must be a JSON object")
    payload = reading.get("payload") or {}
    for key in ("siteId", "berthId", "lineId"):
        if not payload.get(key):
            raise ValueError(f"missing payload.{key}")
    freq_hz = payload.get("freqHz", reading.get("freqHz"))
    if freq_hz is None:
        raise ValueError("missing payload.freqHz")
    freq_hz = float(freq_hz)

    rho = load_ratio(freq_hz)
    now = reading.get("occurredAt") or utcnow_iso()

    # AE feature proxies derived monotonically from the load ratio.
    features = {
        "amplitudeDbAe": round(_lerp(45.0, 96.0, rho), 2),
        "freqLowKhz": round(_lerp(18.0, 26.0, rho), 2),
        "freqHighKhz": round(_lerp(120.0, 205.0, rho), 2),
        "durationMs": round(_lerp(0.6, 3.8, rho), 2),
        "hitCount": int(round(_lerp(2, 28, rho))),
        "snrDb": round(_lerp(6.0, 62.0, rho), 2),
        "signalType": _signal_type(rho),
    }
    context = {
        "ambientNoiseDb": float(payload.get("ambientNoiseDb", 40.0)),
        "rainMmh": float(payload.get("rainMmh", 0.0)),
        "windMps": float(payload.get("windMps", 0.0)),
        "craneActive": int(payload.get("craneActive", 0)),
        # piezo provenance (extra fields; preserved on the stored event):
        "sensorKind": "piezo",
        "structuralFreqHz": round(freq_hz, 2),
        "loadRatio": round(rho, 4),
    }
    src = reading.get("source") or {}
    return {
        "schemaVersion": SCHEMA_VERSION,
        "eventType": "ae.feature.detected",
        "eventId": reading.get("eventId") or new_event_id(),
        "traceId": reading.get("traceId") or new_trace_id(),
        "occurredAt": now,
        "sentAt": reading.get("sentAt") or now,
        "source": {
            "account": "iot",
            "service": "piezo-adapter",
            "deviceId": (
                src.get("deviceId")
                or reading.get("topicSensorId")
                or payload.get("deviceId")
                or "piezo"
            ),
        },
        "payload": {
            "siteId": payload["siteId"],
            "berthId": payload["berthId"],
            "lineId": payload["lineId"],
            "features": features,
            "context": context,
        },
    }
