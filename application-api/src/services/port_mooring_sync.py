"""Port-MIS → managed fleet sync: every North Port cargo ship in port is moored in the twin.

A ship that is in port is, in reality, made fast to quay bollards. For each
in-port Port-MIS vessel that no active vessel record covers (call-sign match),
the sync registers a vessel (``source=PORT_MIS``) with a standard sensorless
mooring set sized by LOA on its own bollards. Lines stay ``sensorMode=PENDING``,
so they count as "관제 대기" and never raise risk until a sensor is bound.

Departure needs a positive Port-MIS departure report newer than the vessel's
arrival; a ship merely missing from the window is left alone. A sync-created
vessel whose lines are all still sensorless is departed and its mooring set
removed. Any other vessel (operator-registered, or a sensor was bound) only gets
``portMisDepartedAt`` so the operator runs the departure.
"""
from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Optional

from common.ids import utcnow_iso
from models import records
from services.command_service import MAX_LINES_PER_BOLLARD
from models.records import BollardRecord, LineLayout, LineStatus, VesselRecord

SOURCE = "PORT_MIS"
SITE_ID = "busan"
SPAN = 1.1  # bollard spread over 1.1 x LOA, as the twin lays out a ship's posts
DEFAULT_LOA = 150.0


def line_count(loa_m: Optional[float]) -> int:
    """Standard mooring set (head, breast, spring, stern lines) by LOA."""
    loa = loa_m or DEFAULT_LOA
    if loa < 120:
        return 6
    if loa < 200:
        return 8
    if loa < 280:
        return 10
    return 12


def _key(call_sign: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", call_sign).upper()


def vessel_id(call_sign: str) -> str:
    return f"pm-{_key(call_sign)}"


def _line_prefix(call_sign: str) -> str:
    return f"pml-{_key(call_sign)}-"


def _bollard_prefix(call_sign: str) -> str:
    return f"pmb-{_key(call_sign)}-"


def _when(iso: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None


def _departures(events: list[dict]) -> dict[str, datetime]:
    """Latest Port-MIS departure time per call sign."""
    out: dict[str, datetime] = {}
    for e in events:
        at = _when(e.get("at"))
        cs = e.get("callSign")
        if e.get("event") == "DEPARTURE" and cs and at and (cs not in out or at > out[cs]):
            out[cs] = at
    return out


def _moor(repo, port: dict, existing: Optional[VesselRecord], lines_by_id: dict[str, LineStatus], now: str,
          keep: bool = False) -> VesselRecord:
    """Give a vessel the standard sensorless set. ``keep`` (an adopted operator vessel) keeps the
    operator's name, berth, type and LOA; Port-MIS fills only what is missing."""
    cs = port["callSign"]
    pm_berth = port.get("berth") or (port.get("terminal") or {}).get("name") or ""
    vessel = existing or VesselRecord(vesselId=vessel_id(cs), name=port.get("name") or cs, siteId=SITE_ID,
                                      berthId=pm_berth, createdAt=now, updatedAt=now)
    if not (keep and vessel.name):
        vessel.name = port.get("name") or vessel.name
    if not (keep and vessel.berthId):
        vessel.berthId = pm_berth
    if not (keep and vessel.vesselType):
        vessel.vesselType = port.get("type") or vessel.vesselType
    if not (keep and vessel.lengthOverallM) and port.get("loaEstimateM") is not None:
        vessel.lengthOverallM = port["loaEstimateM"]
    berth, loa = vessel.berthId, vessel.lengthOverallM
    vessel.status = "BERTHED"
    vessel.callSign = cs
    vessel.nationality = port.get("nationality")
    vessel.grossTonnage = port.get("grossTonnage")
    vessel.portCallArrivedAt = port.get("arrivedAt")
    vessel.source = SOURCE
    vessel.portMisDepartedAt = None
    vessel.updatedAt = now
    repo.put_vessel(vessel)

    n = line_count(loa)
    posts = math.ceil(n / MAX_LINES_PER_BOLLARD)
    step = SPAN * (loa or DEFAULT_LOA) / max(1, posts - 1)
    for i in range(posts):
        repo.put_bollard(BollardRecord(
            bollardId=f"{_bollard_prefix(cs)}{i + 1:02d}", siteId=SITE_ID, berthId=berth,
            positionM=round(i * step, 1), createdAt=now, updatedAt=now,
            label=f"{_key(cs)}-{i + 1:02d}", source=SOURCE,
        ))
    for j in range(n):
        line_id = f"{_line_prefix(cs)}{j + 1:02d}"
        bollard_id = f"{_bollard_prefix(cs)}{j // MAX_LINES_PER_BOLLARD + 1:02d}"
        line = lines_by_id.get(line_id)
        if line is None:  # a re-arrival reuses lines the operator kept (e.g. with a sensor bound)
            line = LineStatus(lineId=line_id, siteId=SITE_ID, berthId=berth, riskLevel=records.NORMAL,
                              riskScore=0.0, updatedAt=now, layout=LineLayout(0.0, 0.0, 0.0))
        line.berthId, line.bollardId, line.vesselId, line.updatedAt = berth, bollard_id, vessel.vesselId, now
        repo.upsert_line_status(line)
    return vessel


def _remove_set(repo, call_sign: str, lines: list[LineStatus]) -> None:
    """Delete a sync-created mooring set: sensorless lines, then bollards nothing holds any more."""
    prefix = _line_prefix(call_sign)
    for line in lines:
        if line.lineId.startswith(prefix) and not line.provisioned:
            repo.delete_line(line.lineId)
    kept = {l.bollardId for l in repo.list_lines() if l.bollardId}
    for b in repo.list_bollards():
        if b.source == SOURCE and b.bollardId.startswith(_bollard_prefix(call_sign)) and b.bollardId not in kept:
            repo.delete_bollard(b.bollardId)


def _unmoor(repo, vessel: VesselRecord, lines: list[LineStatus], now: str) -> None:
    """Depart a sync-created vessel and remove its mooring set."""
    _remove_set(repo, vessel.callSign or "", lines)
    vessel.status = "DEPARTED"
    vessel.portMisDepartedAt = None
    vessel.updatedAt = now
    repo.put_vessel(vessel)


def sync(repo, data: dict) -> dict:
    """Reconcile vessels with one Port-MIS snapshot (``port_call_service.port_calls()``)."""
    if data.get("stale"):
        return {"skipped": "stale"}
    now = utcnow_iso()
    in_port: dict[str, dict] = {}
    for v in data.get("inPort", []):  # newest arrival first; keep it if a call sign repeats
        if v.get("callSign"):
            in_port.setdefault(v["callSign"], v)
    departures = _departures(data.get("events", []))
    vessels = repo.list_vessels()
    lines = repo.list_lines()
    lines_by_id = {l.lineId: l for l in lines}
    active = {v.callSign: v for v in vessels if v.callSign and v.status != "DEPARTED"}
    out: dict[str, list[str]] = {"moored": [], "adopted": [], "departed": [], "notified": [], "cleared": [], "swept": []}
    holding = {l.vesselId for l in lines if l.vesselId}

    # an operator departure (POST /departure) releases the lines; drop the leftover sensorless set
    for v in vessels:
        if v.source == SOURCE and v.status == "DEPARTED" and v.callSign and v.callSign not in in_port:
            prefix = _line_prefix(v.callSign)
            if any(l.lineId.startswith(prefix) and not l.provisioned and not l.vesselId for l in lines):
                _remove_set(repo, v.callSign, [l for l in lines if not l.vesselId])
                out["swept"].append(v.vesselId)

    for cs, port in in_port.items():
        v = active.get(cs)
        if v is None:
            prior = next((x for x in vessels if x.vesselId == vessel_id(cs)), None)
            out["moored"].append(_moor(repo, port, prior, lines_by_id, now).vesselId)
            continue
        if v.portMisDepartedAt:  # back in the in-port list: withdraw the notice
            v.portMisDepartedAt, v.updatedAt = None, now
            repo.put_vessel(v)
            out["cleared"].append(v.vesselId)
        # a berthed ship in port holds lines in reality: one with none (operator-registered or
        # lines released) gets the standard set and joins the sync (2026-11-24 user request)
        if v.status == "BERTHED" and v.vesselId not in holding:
            out["adopted"].append(_moor(repo, port, v, lines_by_id, now, keep=True).vesselId)

    for cs, v in active.items():
        left = departures.get(cs)
        since = _when(v.portCallArrivedAt) or _when(v.createdAt)  # a report older than this port call is not its departure
        if cs in in_port or left is None or (since and left < since):
            continue
        own = [l for l in lines if l.vesselId == v.vesselId]
        if v.source == SOURCE and not any(l.provisioned for l in own):
            _unmoor(repo, v, lines, now)
            out["departed"].append(v.vesselId)
        elif not v.portMisDepartedAt:
            v.portMisDepartedAt, v.updatedAt = left.isoformat(), now
            repo.put_vessel(v)
            out["notified"].append(v.vesselId)
    return out
