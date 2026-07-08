"""Write-side services for admin/manual CRUD on lines, events and alerts.

These back the REST create/update/delete routes. They operate on the repository
only and do NOT run the ML pipeline (use the ingestion path for real inference).
"""
from __future__ import annotations

from typing import Optional

from common.errors import (
    AppError,
    ALERT_NOT_FOUND,
    ALREADY_EXISTS,
    EVENT_NOT_FOUND,
    LINE_NOT_FOUND,
    VALIDATION_ERROR,
    VESSEL_NOT_FOUND,
)
from common.ids import new_event_id, new_id, new_trace_id, utcnow_iso
from models import records
from models.records import EventRecord, LineLayout, LineStatus, Point, SnapbackZone, VesselRecord


def _optnum(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        raise AppError(VALIDATION_ERROR, f"expected a number, got {v!r}")


# --- helpers -----------------------------------------------------------------
def _require(body: dict, keys: list[str]) -> None:
    if not isinstance(body, dict):
        raise AppError(VALIDATION_ERROR, "request body must be a JSON object")
    missing = [k for k in keys if body.get(k) in (None, "")]
    if missing:
        raise AppError(VALIDATION_ERROR, f"missing required field(s): {', '.join(missing)}")


def _validate_risk(level: str) -> None:
    if level not in records.RISK_LEVELS:
        raise AppError(VALIDATION_ERROR, f"invalid riskLevel {level!r} (NORMAL|CAUTION|DANGER)")


def _parse_zone(d) -> Optional[SnapbackZone]:
    if not d:
        return None
    try:
        return SnapbackZone(
            radiusMeters=float(d["radiusMeters"]),
            polygon=[Point(x=float(p["x"]), y=float(p["y"])) for p in d["polygon"]],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AppError(VALIDATION_ERROR, f"invalid snapbackZone: {exc}")


def _layout(d, base: Optional[LineLayout] = None) -> LineLayout:
    d = d or {}
    b = base or LineLayout(0.0, 0.0, 0.0)
    return LineLayout(
        anchorX=float(d.get("anchorX", b.anchorX)),
        anchorY=float(d.get("anchorY", b.anchorY)),
        headingDeg=float(d.get("headingDeg", b.headingDeg)),
    )


# --- lines -------------------------------------------------------------------
def create_line(repo, body: dict) -> dict:
    _require(body, ["lineId", "siteId", "berthId"])
    line_id = body["lineId"]
    if repo.get_line(line_id) is not None:
        raise AppError(ALREADY_EXISTS, f"lineId {line_id} already exists", 409)
    risk = body.get("riskLevel", records.NORMAL)
    _validate_risk(risk)
    line = LineStatus(
        lineId=line_id,
        siteId=body["siteId"],
        berthId=body["berthId"],
        riskLevel=risk,
        riskScore=float(body.get("riskScore", 0.0)),
        updatedAt=utcnow_iso(),
        layout=_layout(body.get("layout")),
        lastEventId=body.get("lastEventId"),
        snapbackZone=_parse_zone(body.get("snapbackZone")),
        deviceOnline=bool(body.get("deviceOnline", True)),
        vesselId=body.get("vesselId") or None,
    )
    repo.upsert_line_status(line)
    return line.to_dict()


def update_line(repo, line_id: str, body: dict) -> dict:
    line = repo.get_line(line_id)
    if line is None:
        raise AppError(LINE_NOT_FOUND, f"lineId {line_id} was not found", 404)
    if "siteId" in body:
        line.siteId = body["siteId"]
    if "berthId" in body:
        line.berthId = body["berthId"]
    if "layout" in body:
        line.layout = _layout(body["layout"], line.layout)
    if "riskLevel" in body:
        _validate_risk(body["riskLevel"])
        line.riskLevel = body["riskLevel"]
    if "riskScore" in body:
        line.riskScore = float(body["riskScore"])
    if "deviceOnline" in body:
        line.deviceOnline = bool(body["deviceOnline"])
    if "lastEventId" in body:
        line.lastEventId = body["lastEventId"]
    if "snapbackZone" in body:
        line.snapbackZone = _parse_zone(body["snapbackZone"])
    if "vesselId" in body:
        line.vesselId = body["vesselId"] or None
    line.updatedAt = utcnow_iso()
    repo.upsert_line_status(line)
    return line.to_dict()


def delete_line(repo, line_id: str) -> dict:
    if not repo.delete_line(line_id):
        raise AppError(LINE_NOT_FOUND, f"lineId {line_id} was not found", 404)
    return {"deleted": True, "lineId": line_id}


# --- events ------------------------------------------------------------------
def create_event(repo, body: dict) -> dict:
    _require(body, ["lineId", "riskLevel"])
    _validate_risk(body["riskLevel"])
    event_id = body.get("eventId") or new_event_id()
    if repo.get_event(event_id) is not None:
        raise AppError(ALREADY_EXISTS, f"eventId {event_id} already exists", 409)
    now = utcnow_iso()
    line = repo.get_line(body["lineId"])
    event = EventRecord(
        eventId=event_id,
        traceId=body.get("traceId") or new_trace_id(),
        lineId=body["lineId"],
        siteId=body.get("siteId") or (line.siteId if line else ""),
        berthId=body.get("berthId") or (line.berthId if line else ""),
        riskLevel=body["riskLevel"],
        riskScore=float(body.get("riskScore", 0.0)),
        classProbabilities=body.get("classProbabilities") or {},
        modelVersion=body.get("modelVersion", "manual"),
        occurredAt=body.get("occurredAt") or now,
        createdAt=now,
        features=body.get("features") or {},
        context=body.get("context") or {},
        snapbackZone=_parse_zone(body.get("snapbackZone")),
        alertMessage=body.get("alertMessage"),
        acknowledged=bool(body.get("acknowledged", False)),
    )
    repo.put_event(event)
    return event.to_dict()


def update_event(repo, event_id: str, body: dict) -> dict:
    event = repo.get_event(event_id)
    if event is None:
        raise AppError(EVENT_NOT_FOUND, f"eventId {event_id} was not found", 404)
    if "riskLevel" in body:
        _validate_risk(body["riskLevel"])
        event.riskLevel = body["riskLevel"]
    if "riskScore" in body:
        event.riskScore = float(body["riskScore"])
    if "classProbabilities" in body:
        event.classProbabilities = body["classProbabilities"] or {}
    if "modelVersion" in body:
        event.modelVersion = body["modelVersion"]
    if "features" in body:
        event.features = body["features"] or {}
    if "context" in body:
        event.context = body["context"] or {}
    if "alertMessage" in body:
        event.alertMessage = body["alertMessage"]
    if "snapbackZone" in body:
        event.snapbackZone = _parse_zone(body["snapbackZone"])
    if "acknowledged" in body:
        event.acknowledged = bool(body["acknowledged"])
        event.acknowledgedAt = utcnow_iso() if event.acknowledged else None
    repo.put_event(event)
    return event.to_dict()


def delete_event(repo, event_id: str) -> dict:
    if not repo.delete_event(event_id):
        raise AppError(EVENT_NOT_FOUND, f"eventId {event_id} was not found", 404)
    return {"deleted": True, "eventId": event_id}


# --- alerts ------------------------------------------------------------------
def delete_alert(repo, alert_id: str) -> dict:
    if not repo.delete_alert(alert_id):
        raise AppError(ALERT_NOT_FOUND, f"alertId {alert_id} was not found", 404)
    return {"deleted": True, "alertId": alert_id}


# --- vessels -----------------------------------------------------------------
def create_vessel(repo, body: dict) -> dict:
    _require(body, ["name"])
    vessel_id = body.get("vesselId") or new_id("vessel")
    if repo.get_vessel(vessel_id) is not None:
        raise AppError(ALREADY_EXISTS, f"vesselId {vessel_id} already exists", 409)
    now = utcnow_iso()
    vessel = VesselRecord(
        vesselId=vessel_id,
        name=body["name"],
        siteId=body.get("siteId", ""),
        berthId=body.get("berthId", ""),
        createdAt=now,
        updatedAt=now,
        imo=body.get("imo") or None,
        vesselType=body.get("vesselType") or None,
        lengthOverallM=_optnum(body.get("lengthOverallM")),
        lat=_optnum(body.get("lat")),
        lon=_optnum(body.get("lon")),
        status=body.get("status", "BERTHED"),
    )
    repo.put_vessel(vessel)
    return vessel.to_dict()


def update_vessel(repo, vessel_id: str, body: dict) -> dict:
    vessel = repo.get_vessel(vessel_id)
    if vessel is None:
        raise AppError(VESSEL_NOT_FOUND, f"vesselId {vessel_id} was not found", 404)
    for key in ("name", "siteId", "berthId", "imo", "vesselType", "status"):
        if key in body:
            setattr(vessel, key, body[key])
    for key in ("lengthOverallM", "lat", "lon"):
        if key in body:
            setattr(vessel, key, _optnum(body[key]))
    vessel.updatedAt = utcnow_iso()
    repo.put_vessel(vessel)
    return vessel.to_dict()


def delete_vessel(repo, vessel_id: str) -> dict:
    if not repo.delete_vessel(vessel_id):
        raise AppError(VESSEL_NOT_FOUND, f"vesselId {vessel_id} was not found", 404)
    return {"deleted": True, "vesselId": vessel_id}
