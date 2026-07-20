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

import math
import os
from datetime import datetime, timezone

from common.ids import new_event_id, new_trace_id, utcnow_iso
from models.contracts import SCHEMA_VERSION

# Tunable calibration: slack baseline vs. near-MBL critical natural frequency.
# Demo calibration (2026-07-15): 1 Hz slack → 6 Hz critical, so the ESP32's
# integer readings map 1–2 NORMAL / 3–5 CAUTION / 6+ DANGER (see
# inference_service piezo frequency policy).
FREQ_SLACK_HZ = float(os.getenv("PIEZO_FREQ_SLACK_HZ", "1.0"))
FREQ_CRIT_HZ = float(os.getenv("PIEZO_FREQ_CRIT_HZ", "6.0"))

# Operator-tunable severity bands, persisted via the settings API. Stored
# values override the env defaults at runtime without a redeploy.
BAND_SETTING_ID = "piezo-bands"
BAND_KEYS = ("minActiveHz", "normalMaxHz", "cautionMaxHz")


def band_settings(repo=None) -> dict:
    """Effective frequency bands: stored operator settings over env defaults.

    Bands: f < minActiveHz → idle telemetry; < normalMaxHz → NORMAL;
    < cautionMaxHz → CAUTION; otherwise DANGER.
    """
    defaults = {
        "minActiveHz": max(0.0, _env_float("PIEZO_MIN_ACTIVE_HZ", FREQ_SLACK_HZ)),
        "normalMaxHz": _env_float("PIEZO_NORMAL_MAX_HZ", 3.0),
        "cautionMaxHz": _env_float("PIEZO_CAUTION_MAX_HZ", 6.0),
    }
    if repo is None:
        return defaults
    try:
        stored = repo.get_setting(BAND_SETTING_ID) or {}
    except Exception:  # noqa: BLE001 - settings must never break ingestion
        return defaults
    effective = dict(defaults)
    for key in BAND_KEYS:
        value = stored.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            value = float(value)
            if math.isfinite(value) and value >= 0:
                effective[key] = value
    return effective


# ignore_reason codes. BELOW_ACTIVE_FREQUENCY is the only telemetry-grade one:
# the value is a real current measurement (idle/slack band) and may be shown
# live on the dashboard — it just must not produce an ML event.
BELOW_ACTIVE_FREQUENCY = "BELOW_ACTIVE_FREQUENCY"
STALE_READING = "STALE_READING"
FUTURE_READING = "FUTURE_READING"
OUT_OF_ORDER_READING = "OUT_OF_ORDER_READING"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _utc_datetime(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("occurredAt must be an ISO 8601 UTC timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError("occurredAt must include a timezone")
    return parsed.astimezone(timezone.utc)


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


def ignore_reason(
    feature_event: dict,
    line,
    *,
    now: datetime | None = None,
    active_floor: float | None = None,
) -> str | None:
    """Classify delayed, out-of-order and idle-band device readings.

    Time validity is checked first: a reading must be current and in order
    before it can count as telemetry at all. Only then is the active floor
    applied — BELOW_ACTIVE_FREQUENCY readings (default floor = calibrated
    slack baseline, 1 Hz) are published as live telemetry by the handler but
    never create ML events, so sub-1 Hz idle artefacts cannot spam the model.
    """
    context = feature_event["payload"]["context"]
    freq_hz = float(context["structuralFreqHz"])

    occurred = _utc_datetime(feature_event["occurredAt"])
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    max_age = max(0.0, _env_float("PIEZO_MAX_EVENT_AGE_SECONDS", 30.0))
    future_skew = max(0.0, _env_float("PIEZO_MAX_FUTURE_SKEW_SECONDS", 5.0))
    if max_age and (current - occurred).total_seconds() > max_age:
        return STALE_READING
    if (occurred - current).total_seconds() > future_skew:
        return FUTURE_READING

    previous = getattr(line, "lastMeasurementAt", None)
    if previous and occurred <= _utc_datetime(previous):
        return OUT_OF_ORDER_READING

    if active_floor is None:
        active_floor = max(0.0, _env_float("PIEZO_MIN_ACTIVE_HZ", FREQ_SLACK_HZ))
    if freq_hz < active_floor:
        return BELOW_ACTIVE_FREQUENCY
    return None


def _signal_type(rho: float) -> str:
    if rho >= 0.66:
        return "High amplitude"
    if rho >= 0.33:
        return "Medium amplitude"
    return "Low amplitude"


def resolve_sensor_id(reading: dict) -> str:
    """Return the IoT Rule topic identity and reject a forged body identity."""
    if not isinstance(reading, dict):
        raise ValueError("piezo reading must be a JSON object")
    source = reading.get("source") or {}
    if not isinstance(source, dict):
        raise ValueError("source must be a JSON object")
    topic_sensor_id = str(reading.get("topicSensorId") or "").strip()
    source_device_id = str(source.get("deviceId") or "").strip()
    if topic_sensor_id and source_device_id and topic_sensor_id.lower() != source_device_id.lower():
        raise ValueError("source.deviceId must match the sensorId in the MQTT topic")
    sensor_id = topic_sensor_id or source_device_id
    if not sensor_id:
        raise ValueError("missing sensor identity (topicSensorId/source.deviceId)")
    return sensor_id


def to_feature_event(reading: dict, line, sensor_id: str | None = None) -> dict:
    """Convert a piezo frequency reading into an ae.feature.detected v2 envelope.

    The IoT payload owns only the measurement.  line/site/berth are copied from
    the backend's current sensor assignment supplied by the handler.
    """
    if not isinstance(reading, dict):
        raise ValueError("piezo reading must be a JSON object")
    payload = reading.get("payload") or {}
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    freq_hz = payload.get("freqHz", reading.get("freqHz"))
    if freq_hz is None:
        raise ValueError("missing payload.freqHz")
    freq_hz = float(freq_hz)
    # 0 Hz is a valid idle reading (device alive, line at rest): it flows as
    # realtime telemetry via the sub-floor band and never creates an ML event.
    if not math.isfinite(freq_hz) or freq_hz < 0:
        raise ValueError("payload.freqHz must be a finite number of at least 0")

    sensor_id = sensor_id or resolve_sensor_id(reading)

    rho = load_ratio(freq_hz)
    occurred = _utc_datetime(reading.get("occurredAt") or utcnow_iso())
    now = occurred.strftime("%Y-%m-%dT%H:%M:%S.") + f"{occurred.microsecond // 1000:03d}Z"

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
            "deviceId": sensor_id,
        },
        "payload": {
            "siteId": line.siteId,
            "berthId": line.berthId,
            "lineId": line.lineId,
            "features": features,
            "context": context,
        },
    }
