"""Web-managed tension sensor ↔ mooring line binding (settings item ``tension-binding``).

A stored binding wins over the lineId the laptop gateway sends (--s1-line /
--s2-line), so operators move sensor 1/2 between lines without touching the
laptop. A channel with no stored binding keeps using the gateway's lineId.
"""
from __future__ import annotations

from common.errors import AppError, LINE_NOT_FOUND, SENSOR_ALREADY_BOUND, VALIDATION_ERROR
from common.ids import utcnow_iso
from models import records
from services.tension_control import DEVICE_ID

SETTING_ID = "tension-binding"
CHANNELS = (1, 2)


def channel_lines(repo) -> dict[int, str]:
    stored = (repo.get_setting(SETTING_ID) or {}).get("channels") or {}
    return {int(k): v for k, v in stored.items() if int(k) in CHANNELS and v}


def get(repo) -> dict:
    lines = channel_lines(repo)
    stored = repo.get_setting(SETTING_ID) or {}
    return {
        "channels": [{"channel": c, "lineId": lines.get(c)} for c in CHANNELS],
        "updatedAt": stored.get("updatedAt"),
    }


def bind(repo, body: dict | None) -> dict:
    body = body or {}
    channel = body.get("channel")
    if isinstance(channel, bool) or channel not in CHANNELS:
        raise AppError(VALIDATION_ERROR, "channel은 1 또는 2여야 합니다.", 400)
    line_id = str(body.get("lineId") or "").strip() or None
    line = repo.get_line(line_id) if line_id else None
    if line_id and line is None:
        raise AppError(LINE_NOT_FOUND, f"lineId {line_id} was not found", 404)
    if line and line.sensorMode == records.SENSOR_DEVICE and not records.is_tension_sensor_id(line.sensorId):
        raise AppError(SENSOR_ALREADY_BOUND, f"line {line_id} already has piezo sensor {line.sensorId}", 409)

    before = channel_lines(repo)
    after = dict(before)
    after.pop(channel, None)
    if line_id:
        # One line carries one load cell: moving it here frees the other channel.
        after = {c: l for c, l in after.items() if l != line_id}
        after[channel] = line_id
    repo.put_setting(SETTING_ID, {"channels": {str(c): l for c, l in after.items()}, "updatedAt": utcnow_iso()})
    # Unbound lines stop showing the old sensor at once instead of going stale.
    for stale in set(before.values()) - set(after.values()):
        repo.clear_line_tension(stale)
        _set_sensor(repo, stale, None)
    for c, l in after.items():
        if before.get(c) != l:
            _set_sensor(repo, l, records.tension_sensor_id(DEVICE_ID, c))
    return get(repo)


def _set_sensor(repo, line_id: str, sensor_id: str | None) -> None:
    """Formal IoT binding: DEVICE + "<thing>#<channel>" while bound, PENDING after.

    shortcut: one gateway Thing (tension_control.DEVICE_ID); store the Thing per
    binding when a second Arduino gateway is added.
    """
    line = repo.get_line(line_id)
    if line is None:
        return
    now = utcnow_iso()
    if sensor_id:
        line.sensorMode, line.sensorId, line.sensorBoundAt = records.SENSOR_DEVICE, sensor_id, now
    elif records.is_tension_sensor_id(line.sensorId):
        line.sensorMode, line.sensorId, line.sensorBoundAt = records.SENSOR_PENDING, None, None
        line.deviceOnline = False
    else:
        return
    line.updatedAt = now
    repo.upsert_line_status(line)


def resolve(repo, channels: list[dict]) -> list[dict]:
    """Apply the stored binding to ingest channels (each has channel and lineId)."""
    bound = channel_lines(repo)
    if not bound:
        return channels
    taken = set(bound.values())
    out = []
    for ch in channels:
        if ch["channel"] in bound:
            out.append({**ch, "lineId": bound[ch["channel"]]})
        elif ch["lineId"] not in taken:  # gateway default would collide with a web binding
            out.append(ch)
    return out
