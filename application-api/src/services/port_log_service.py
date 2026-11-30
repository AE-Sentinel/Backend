"""Automatic control log (관제일지): one time-ordered list from every source the system sees.

Sources: Port-MIS arrivals/departures (North Port cargo, last 14 days), mooring risk
events (CAUTION/DANGER), dispatched alerts, managed vessel status (latest change
only; no berthing history is stored) and pilotage wind threshold crossings (last 24 h).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Callable

from common.errors import VALIDATION_ERROR, AppError
from models import records
from services import marine_service, port_call_service

log = logging.getLogger(__name__)

MAX_RANGE = timedelta(days=14)  # Port-MIS window
MAX_ENTRIES = 1000
KST = port_call_service.KST
VESSEL_STATUS_LABEL = {"BERTHED": "접안", "APPROACHING": "접근", "DEPARTED": "출항"}
PILOTAGE_LABEL = {"NORMAL": "정상", "APPROACHING": "근접", "EXCEEDED": "초과", "UNKNOWN": "미상"}


def _parse(value: str | None, name: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AppError(VALIDATION_ERROR, f"{name} must be ISO-8601") from exc
    return dt if dt.tzinfo else dt.replace(tzinfo=KST)


def _in(at: str | None, start: datetime, end: datetime) -> bool:
    if not at:
        return False
    try:
        dt = datetime.fromisoformat(at.replace("Z", "+00:00"))
    except ValueError:
        return False
    return start <= (dt if dt.tzinfo else dt.replace(tzinfo=KST)) <= end


def build_log(repo, start: datetime, end: datetime, port_calls: dict | None, marine: dict | None) -> list[dict]:
    out: list[dict] = []
    for e in (port_calls or {}).get("events", []):
        if _in(e["at"], start, end):
            verb = "입항" if e["event"] == "ARRIVAL" else "출항"
            out.append({
                "at": e["at"], "kind": f"PORT_{e['event']}", "source": "PORT_MIS",
                "title": f"{e['name']} {verb}", "detail": f"{e['type']} · {e['berth']}",
                "vesselName": e["name"], "callSign": e["callSign"], "berth": e["berth"],
                "shipKind": e.get("kind"), "grossTonnage": e.get("grossTonnage"),
            })
    for ev in repo.list_events(risk_level="ABNORMAL", limit=500):
        if _in(ev.occurredAt, start, end):
            out.append({
                "at": ev.occurredAt, "kind": "RISK_EVENT", "source": "SENSOR",
                "title": f"{ev.lineId} {'위험' if ev.riskLevel == records.DANGER else '주의'} 판정",
                "detail": f"위험 점수 {ev.riskScore:.2f}", "lineId": ev.lineId,
                "riskLevel": ev.riskLevel, "riskScore": ev.riskScore, "eventId": ev.eventId,
            })
    for al in repo.list_alerts(limit=500):
        if _in(al.sentAt, start, end):
            out.append({
                "at": al.sentAt, "kind": "ALERT", "source": "ALERT",
                "title": f"{al.lineId} 경보 발송", "detail": f"{al.channel} · {al.riskLevel}",
                "lineId": al.lineId, "riskLevel": al.riskLevel, "eventId": al.eventId,
            })
    for v in repo.list_vessels():
        if _in(v.updatedAt, start, end):
            out.append({
                "at": v.updatedAt, "kind": "VESSEL_STATUS", "source": "MANAGED",
                "title": f"{v.name} {VESSEL_STATUS_LABEL.get(v.status, v.status)}",
                "detail": f"{v.berthId or '–'} 선석 · 최근 상태 변경만 기록",
                "vesselName": v.name, "vesselId": v.vesselId, "berth": v.berthId,
            })
    for c in (marine or {}).get("pilotageEvents", []):
        if _in(c["at"], start, end):
            out.append({
                "at": c["at"], "kind": "WIND_THRESHOLD", "source": "KHOA",
                "title": f"도선 기준 {PILOTAGE_LABEL[c['from']]} → {PILOTAGE_LABEL[c['to']]}",
                "detail": f"풍속 {c['windMs']} m/s · 최대순간 {c['gustMs']} m/s (기준 15 m/s)",
                "status": c["to"],
            })
    out.sort(key=lambda x: _parse(x["at"], "at"), reverse=True)
    return out[:MAX_ENTRIES]


def port_log(
    repo,
    from_: str | None,
    to: str | None,
    clock: Callable[[], datetime] = lambda: datetime.now(KST),
) -> dict:
    now = clock()
    end = _parse(to, "to") or now
    start = _parse(from_, "from") or end - timedelta(hours=24)
    if start >= end:
        raise AppError(VALIDATION_ERROR, "from must be before to")
    if end - start > MAX_RANGE:
        raise AppError(VALIDATION_ERROR, "range must be 14 days or less")
    sources = {}
    for name, fn in (("portCalls", port_call_service.port_calls), ("marine", marine_service.marine_context)):
        try:
            sources[name] = fn()
        except AppError as exc:  # one dead upstream must not hide the sensor log
            log.warning("port log source %s unavailable: %s", name, exc.message)
            sources[name] = None
    entries = build_log(repo, start, end, sources["portCalls"], sources["marine"])
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "entries": entries,
        "truncated": len(entries) >= MAX_ENTRIES,
        "unavailable": [k for k, v in sources.items() if v is None],
        "generatedAt": now.isoformat(),
    }
