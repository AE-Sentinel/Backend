"""Real-time IoT sensor presence and heartbeat timeout handling."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from common.ids import new_trace_id, utcnow_iso
from models import contracts, records
from services import realtime

CONNECTED = "CONNECTED"
DISCONNECTED = "DISCONNECTED"
HEARTBEAT = "HEARTBEAT"
TIMEOUT_SWEEP = "TIMEOUT_SWEEP"


def _as_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _event_time(event: dict) -> str:
    """Use AWS lifecycle time when present; heartbeat uses Lambda receipt time."""
    timestamp = event.get("timestamp")
    if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
        dt = datetime.fromtimestamp(float(timestamp) / 1000.0, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"
    return utcnow_iso()


def _sensor_id(event: dict) -> str:
    source = event.get("source") or {}
    if not isinstance(source, dict):
        raise ValueError("source must be a JSON object")
    topic_id = str(event.get("topicSensorId") or "").strip()
    body_id = str(
        source.get("deviceId")
        or event.get("clientId")
        or event.get("deviceId")
        or ""
    ).strip()
    if topic_id and body_id and topic_id.lower() != body_id.lower():
        raise ValueError("message device identity must match the MQTT topic client/sensor id")
    sensor_id = topic_id or body_id
    if not sensor_id:
        raise ValueError("missing sensor identity")
    return sensor_id


def _push(repo, line, *, offline: bool, sent_at: str) -> None:
    data = {
        "lineId": line.lineId,
        "riskLevel": line.riskLevel,
        "riskScore": line.riskScore,
        "deviceOnline": line.deviceOnline,
    }
    if line.lastSeenAt:
        data["lastSeenAt"] = line.lastSeenAt
    realtime.push(
        repo,
        contracts.build_ws_message(
            contracts.WS_DEVICE_OFFLINE if offline else contracts.WS_LINE_STATUS_UPDATED,
            new_trace_id(),
            data,
            sent_at,
        ),
    )


def clear_line_risk_if_idle(repo, line, feature_event: dict) -> bool:
    """Idle-band reading ⇒ the rope is at rest (load ratio ≈ 0).

    The frequency band policy already classifies sub-floor readings as normal;
    only ML event creation is skipped. Deterministically return the shown
    status to NORMAL (monotonic by measurement time) so the dashboard does not
    keep an old CAUTION/DANGER while live telemetry reads idle.
    """
    now = utcnow_iso()
    previous = repo.apply_line_idle_status(
        line.lineId, feature_event["occurredAt"], updated_at=now
    )
    if previous is None:
        return False
    if previous != records.NORMAL:
        realtime.push(
            repo,
            contracts.build_ws_message(
                contracts.WS_LINE_STATUS_UPDATED,
                feature_event["traceId"],
                {
                    "lineId": line.lineId,
                    "riskLevel": records.NORMAL,
                    "riskScore": 0.0,
                    "occurredAt": feature_event["occurredAt"],
                    "statusCurrent": True,
                    "snapbackZone": None,
                    "deviceOnline": True,
                },
                now,
            ),
        )
    return True


def publish_piezo_reading(repo, line, feature_event: dict) -> dict | None:
    """Push an accepted raw piezo value before slow model inference.

    Sensor telemetry and device presence must not wait for SageMaker. The
    durable event/risk update is published later by ``inference_service.run``.
    """
    now = utcnow_iso()
    context = feature_event["payload"]["context"]
    line = repo.accept_line_measurement(line.lineId, feature_event["occurredAt"], now)
    if line is None:
        return None
    measurement = {
        "sensorKind": "PIEZO",
        "eventId": feature_event["eventId"],
        "freqHz": float(context["structuralFreqHz"]),
        "loadRatio": float(context["loadRatio"]),
    }
    if line.sensorId:
        measurement["sensorId"] = line.sensorId
    data = {
        "lineId": line.lineId,
        # Keep the most recently completed risk snapshot while this reading is
        # being inferred; the result arrives as a second realtime message.
        "riskLevel": line.riskLevel,
        "riskScore": line.riskScore,
        "occurredAt": feature_event["occurredAt"],
        "deviceOnline": True,
        "lastSeenAt": now,
        "measurement": measurement,
    }
    realtime.push(
        repo,
        contracts.build_ws_message(
            contracts.WS_SENSOR_READING_RECEIVED,
            feature_event["traceId"],
            data,
            now,
        ),
    )
    return data


def record_ignored_reading(repo, line) -> None:
    """An ignored noise/stale packet proves transport presence, not a value."""
    now = utcnow_iso()
    line.deviceOnline = True
    line.lastSeenAt = now
    line.updatedAt = now
    repo.upsert_line_status(line)
    _push(repo, line, offline=False, sent_at=now)


def update(repo, event: dict) -> dict:
    status = str(event.get("sensorStatus") or event.get("eventType") or "").upper()
    if status not in (CONNECTED, DISCONNECTED, HEARTBEAT):
        raise ValueError("sensorStatus must be CONNECTED, DISCONNECTED, or HEARTBEAT")

    sensor_id = _sensor_id(event)
    lines = _lines_of_device(repo, sensor_id)
    if not lines:
        # The lifecycle event is valid, but there is no line state to update.
        return {"status": "UNASSIGNED", "sensorId": sensor_id}

    seen_at = _event_time(event)
    incoming_seen = _as_utc(seen_at)
    updated = []
    for line in lines:
        current_seen = _as_utc(line.lastSeenAt)
        if current_seen and incoming_seen and incoming_seen < current_seen:
            continue
        line.deviceOnline = status != DISCONNECTED
        line.lastSeenAt = seen_at
        line.updatedAt = utcnow_iso()
        repo.upsert_line_status(line)
        _push(repo, line, offline=not line.deviceOnline, sent_at=line.updatedAt)
        updated.append(line.lineId)
    if not updated:
        return {
            "status": "IGNORED_STALE",
            "sensorId": sensor_id,
            "lineId": lines[0].lineId,
            "lastSeenAt": lines[0].lastSeenAt,
        }
    return {
        "status": "UPDATED",
        "sensorId": sensor_id,
        "lineId": updated[0],
        "lineIds": updated,
        "deviceOnline": status != DISCONNECTED,
        "lastSeenAt": seen_at,
    }


def _lines_of_device(repo, device_id: str) -> list:
    """DEVICE lines owned by one IoT Thing: the piezo line (sensorId == thing) and
    load-cell channel lines (sensorId == "thing#n")."""
    wanted = device_id.strip().lower()
    out = []
    for line in repo.list_lines():
        sid = (line.sensorId or "").strip().lower()
        if line.sensorMode == records.SENSOR_DEVICE and (sid == wanted or sid.startswith(wanted + records.TENSION_SENSOR_SEP)):
            out.append(line)
    return out


def sweep_timeouts(repo, *, now: datetime | None = None) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    timeout_seconds = max(int(os.getenv("SENSOR_HEARTBEAT_TIMEOUT_SECONDS", "120")), 30)
    cutoff = now - timedelta(seconds=timeout_seconds)
    changed: list[str] = []
    sent_at = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"

    for line in repo.list_lines():
        if line.sensorMode != records.SENSOR_DEVICE or not line.deviceOnline:
            continue
        last_seen = _as_utc(line.lastSeenAt)
        if last_seen is not None and last_seen >= cutoff:
            continue
        line.deviceOnline = False
        line.updatedAt = sent_at
        repo.upsert_line_status(line)
        _push(repo, line, offline=True, sent_at=sent_at)
        changed.append(line.lineId)

    return {
        "status": "OK",
        "timeoutSeconds": timeout_seconds,
        "offlineLineIds": changed,
        "checkedAt": sent_at,
    }
