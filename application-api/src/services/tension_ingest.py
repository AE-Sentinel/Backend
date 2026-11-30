"""Load-cell tension frames → per-line threshold state (tension.frame.v1).

Path: Arduino AE2 frame → laptop gateway (edge-iot/publish_tension.py) →
IoT topic ``aesentinel/{thingName}/tension`` → this service → WebSocket.

Values are ADC count changes from the zero point, not newtons, and the alarm
is the Arduino's own threshold/hysteresis decision. The line's AI riskLevel,
events, alerts, email and SMS are never touched (2026-11-29 demo decision).
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone

from common.ids import new_trace_id, utcnow_iso
from models import contracts
from services import alert_service, realtime, tension_binding
from services.sensor_presence import _sensor_id

SCHEMA_VERSION = "tension.frame.v1"
LINK_OK = "OK"
LINK_LOST = "LOST"
TRANSPORTS = ("HC06", "USB")
ALARM = 4
ALERT_COOLDOWN = timedelta(minutes=5)
log = logging.getLogger(__name__)
MAX_STATE = 6  # 0 대기 1 영점 2 경보 해제 3 감시 4 경고 5 센서 오류 6 경광등 테스트


def _int(value, name: str, lo: int, hi: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < lo or (hi is not None and value > hi):
        raise ValueError(f"{name} out of range")
    return value


def _flag(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _iso_ms(value) -> tuple[datetime, str]:
    """Parse and re-format so DynamoDB string comparison orders frames correctly."""
    if not isinstance(value, str):
        raise ValueError("observedAt must be an ISO-8601 string")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("observedAt must carry a timezone")
    dt = dt.astimezone(timezone.utc)
    return dt, dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _channels(event: dict, link: str) -> list[dict]:
    channels = event.get("channels")
    if not isinstance(channels, list) or len(channels) != 2:
        raise ValueError("channels must list sensor 1 and sensor 2")
    numbers = [c.get("channel") if isinstance(c, dict) else None for c in channels]
    if sorted(numbers) != [1, 2]:
        raise ValueError("channels must be numbered 1 and 2")
    line_ids = [str(c.get("lineId") or "").strip() for c in channels]
    if not all(line_ids) or line_ids[0] == line_ids[1]:
        raise ValueError("sensor 1 and sensor 2 need two different lineIds")
    out = []
    for c, line_id in zip(channels, line_ids):
        item = {"channel": c["channel"], "lineId": line_id}
        if link == LINK_OK:
            change = _int(c.get("change"), "change", -1)
            item.update(
                state=_int(c.get("state"), "state", 0, MAX_STATE),
                change=None if change == -1 else change,  # -1 = 유효 측정 없음
                onCount=_int(c.get("onCount"), "onCount", 0),
                offCount=_int(c.get("offCount"), "offCount", 0),
            )
        out.append(item)
    return out


def _device(event: dict) -> dict:
    d = event.get("device")
    if not isinstance(d, dict):
        raise ValueError("device must be an object when link is OK")
    return {
        "deviceState": _int(d.get("state"), "device.state", 0, MAX_STATE),
        "armed": _flag(d.get("armed"), "device.armed"),
        "relay": _flag(d.get("relay"), "device.relay"),
        "seq": _int(d.get("seq"), "device.seq", 0),
        "uptimeMs": _int(d.get("uptimeMs"), "device.uptimeMs", 0),
    }


def ingest(repo, event: dict, *, now: datetime | None = None) -> dict:
    if not isinstance(event, dict) or event.get("schemaVersion") != SCHEMA_VERSION:
        raise ValueError(f"schemaVersion must be {SCHEMA_VERSION}")
    device_id = _sensor_id(event)  # also checks topic id == source.deviceId
    transport = (event.get("source") or {}).get("transport")
    if transport not in TRANSPORTS:
        raise ValueError("source.transport must be HC06 or USB")
    link = event.get("link")
    if link not in (LINK_OK, LINK_LOST):
        raise ValueError("link must be OK or LOST")
    observed, observed_at = _iso_ms(event.get("observedAt"))
    channels = tension_binding.resolve(repo, _channels(event, link))
    device = _device(event) if link == LINK_OK else {}

    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    max_age = float(os.getenv("TENSION_MAX_FRAME_AGE_SECONDS", "10"))
    max_skew = float(os.getenv("TENSION_MAX_FUTURE_SKEW_SECONDS", "5"))
    if observed > now + timedelta(seconds=max_skew):
        raise ValueError("observedAt is in the future; check the gateway clock")
    if observed < now - timedelta(seconds=max_age):
        # MQTT backlog after a reconnect: an old frame must not look current.
        return {"status": "IGNORED", "reason": "STALE_FRAME", "observedAt": observed_at}

    received_at = utcnow_iso()
    trace_id = new_trace_id()
    results = {}
    onsets: list[tuple[str, dict]] = []
    for ch in channels:
        line_id = ch.pop("lineId")
        tension = {
            **ch,
            **device,
            "deviceId": device_id,
            "transport": transport,
            "link": link,
            "observedAt": observed_at,
            "receivedAt": received_at,
        }
        outcome, previous = repo.apply_line_tension(line_id, tension)
        results[line_id] = outcome
        if outcome == "APPLIED" and tension.get("state") == ALARM and (previous or {}).get("state") != ALARM:
            onsets.append((line_id, tension))
        if outcome == "APPLIED":
            realtime.push(
                repo,
                contracts.build_ws_message(
                    contracts.WS_TENSION_READING_RECEIVED,
                    trace_id,
                    {"lineId": line_id, "tension": tension},
                    received_at,
                ),
            )
    alerts = []
    for line_id, tension in onsets:  # after the WebSocket pushes: the screen never waits for email/SMS
        try:
            stamp = lambda t: t.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"  # noqa: E731 - one clock for claim and cutoff
            line = repo.get_line(line_id)
            if line is not None and repo.claim_tension_alert(line_id, stamp(now), stamp(now - ALERT_COOLDOWN)):
                alerts.append(alert_service.dispatch_tension(repo, line, tension, trace_id).alertId)
        except Exception:  # noqa: BLE001 - a failed alert must not drop the frame
            log.exception("tension alert failed for %s", line_id)
    return {"status": "OK", "link": link, "observedAt": observed_at, "lines": results, "alerts": alerts}
