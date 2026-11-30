"""Web-managed tension sensor ↔ mooring line binding (settings item ``tension-binding``).

A stored binding wins over the lineId the laptop gateway sends (--s1-line /
--s2-line), so operators move sensor 1/2 between lines without touching the
laptop. A channel with no stored binding keeps using the gateway's lineId.
"""
from __future__ import annotations

from common.errors import AppError, LINE_NOT_FOUND, VALIDATION_ERROR
from common.ids import utcnow_iso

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
    if line_id and repo.get_line(line_id) is None:
        raise AppError(LINE_NOT_FOUND, f"lineId {line_id} was not found", 404)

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
    return get(repo)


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
