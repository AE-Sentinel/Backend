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
    BOLLARD_FULL,
    BOLLARD_IN_USE,
    BOLLARD_NOT_FOUND,
    BOLLARD_NOT_PROVISIONED,
    EVENT_NOT_FOUND,
    LINE_MOORED,
    LINE_NOT_FOUND,
    SENSOR_ALREADY_BOUND,
    VALIDATION_ERROR,
    VESSEL_NOT_FOUND,
)
from common.ids import new_event_id, new_id, new_trace_id, utcnow_iso
from models import records
from models.records import (
    BollardRecord,
    EventRecord,
    LineLayout,
    LineStatus,
    Point,
    SnapbackZone,
    VesselRecord,
)

# Port-safety limit: at most this many mooring lines may share one bollard.
MAX_LINES_PER_BOLLARD = 2


def _optnum(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        raise AppError(VALIDATION_ERROR, f"expected a number, got {v!r}")


def _optint(v) -> Optional[int]:
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        raise AppError(VALIDATION_ERROR, f"expected an integer, got {v!r}")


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
def _assign_bollard(repo, bollard_id: Optional[str], line_id: Optional[str] = None) -> Optional[str]:
    """Validate a line's home bollard.

    The bollard must exist, must have finished its one-time sensor onboarding
    (DEVICE or VIRTUAL — never PENDING) and, per the port-safety limit, may
    hold at most ``MAX_LINES_PER_BOLLARD`` mooring lines (``line_id`` is
    excluded so re-saving an existing line does not count itself).
    """
    if not bollard_id:
        return None
    bollard = repo.get_bollard(bollard_id)
    if bollard is None:
        raise AppError(BOLLARD_NOT_FOUND, f"bollardId {bollard_id} was not found", 404)
    if not bollard.provisioned:
        raise AppError(
            BOLLARD_NOT_PROVISIONED,
            f"bollard {bollard_id} has no sensor bound yet; complete the one-time "
            f"sensor provisioning (DEVICE or VIRTUAL) before attaching lines",
            409,
        )
    others = [
        l for l in repo.list_lines() if l.bollardId == bollard_id and l.lineId != line_id
    ]
    if len(others) >= MAX_LINES_PER_BOLLARD:
        raise AppError(
            BOLLARD_FULL,
            f"bollard {bollard_id} already holds {MAX_LINES_PER_BOLLARD} lines "
            f"(port-safety limit); attach the line to another bollard",
            409,
        )
    return bollard_id


def create_line(repo, body: dict) -> dict:
    # lineId is optional: when omitted we mint one (mooring-xxxxxxxx), mirroring
    # vessel/bollard creation. siteId/berthId are still required.
    _require(body, ["siteId", "berthId"])
    line_id = body.get("lineId") or new_id("mooring")
    if repo.get_line(line_id) is not None:
        raise AppError(ALREADY_EXISTS, f"lineId {line_id} already exists", 409)
    risk = body.get("riskLevel", records.NORMAL)
    _validate_risk(risk)
    vessel_id = body.get("vesselId") or None
    risk_score = float(body.get("riskScore", 0.0))
    # An unmoored line (no vessel made fast) is never at risk.
    if vessel_id is None:
        risk, risk_score = records.NORMAL, 0.0
    line = LineStatus(
        lineId=line_id,
        siteId=body["siteId"],
        berthId=body["berthId"],
        riskLevel=risk,
        riskScore=risk_score,
        updatedAt=utcnow_iso(),
        layout=_layout(body.get("layout")),
        lastEventId=body.get("lastEventId"),
        snapbackZone=_parse_zone(body.get("snapbackZone")),
        deviceOnline=bool(body.get("deviceOnline", True)),
        bollardId=_assign_bollard(repo, body.get("bollardId"), line_id),
        vesselId=vessel_id,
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
    if "bollardId" in body and (body["bollardId"] or None) != line.bollardId:
        # A line under mooring load cannot be re-routed to another bollard —
        # the vessel must depart (releasing the line) first.
        if line.vesselId is not None:
            raise AppError(
                LINE_MOORED,
                f"line {line_id} is moored to vessel {line.vesselId}; "
                f"depart the vessel before remapping its bollard",
                409,
            )
        line.bollardId = _assign_bollard(repo, body["bollardId"], line_id)
    if "vesselId" in body:
        line.vesselId = body["vesselId"] or None
    # An unmoored line (no vessel made fast) is never at risk.
    if line.vesselId is None:
        line.riskLevel = records.NORMAL
        line.riskScore = 0.0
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


# --- bollards (fixed shore assets) --------------------------------------------
def _sensor_binding(body: dict) -> tuple[str, Optional[str]]:
    """Validate a (sensorMode, sensorId) pair from a request body."""
    mode = body.get("sensorMode") or records.SENSOR_PENDING
    if mode not in records.SENSOR_MODES:
        raise AppError(
            VALIDATION_ERROR, f"invalid sensorMode {mode!r} (PENDING|DEVICE|VIRTUAL)"
        )
    sensor_id = (body.get("sensorId") or "").strip() or None
    if mode == records.SENSOR_DEVICE and not sensor_id:
        raise AppError(VALIDATION_ERROR, "DEVICE mode requires a sensorId")
    if mode != records.SENSOR_DEVICE:
        sensor_id = None
    return mode, sensor_id


def create_bollard(repo, body: dict) -> dict:
    _require(body, ["siteId", "berthId"])
    bollard_id = body.get("bollardId") or new_id("bollard")
    if repo.get_bollard(bollard_id) is not None:
        raise AppError(ALREADY_EXISTS, f"bollardId {bollard_id} already exists", 409)
    now = utcnow_iso()
    # The one-time sensor onboarding may happen right at creation (실센서 연동
    # 또는 가상 모드 선택); otherwise the bollard stays PENDING until
    # POST /v1/bollards/{id}/sensor completes it.
    mode, sensor_id = _sensor_binding(body)
    bollard = BollardRecord(
        bollardId=bollard_id,
        siteId=body["siteId"],
        berthId=body["berthId"],
        positionM=float(body.get("positionM", 0.0)),
        createdAt=now,
        updatedAt=now,
        label=body.get("label") or None,
        twinSlot=_optint(body.get("twinSlot")),
        sensorMode=mode,
        sensorId=sensor_id,
        sensorBoundAt=now if mode != records.SENSOR_PENDING else None,
    )
    repo.put_bollard(bollard)
    return bollard.to_dict()


def provision_bollard_sensor(repo, bollard_id: str, body: dict) -> dict:
    """One-time sensor onboarding for a bollard (첫 1회 센서 연동).

    PENDING → DEVICE(sensorId 필수) 또는 VIRTUAL. The only later transition is
    VIRTUAL → DEVICE (실물 센서를 나중에 설치하는 경우); a DEVICE binding is
    final and re-provisioning is refused with ``SENSOR_ALREADY_BOUND``.
    """
    bollard = repo.get_bollard(bollard_id)
    if bollard is None:
        raise AppError(BOLLARD_NOT_FOUND, f"bollardId {bollard_id} was not found", 404)
    body = body or {}
    if not body.get("sensorMode"):
        raise AppError(VALIDATION_ERROR, "sensorMode is required (DEVICE|VIRTUAL)")
    mode, sensor_id = _sensor_binding(body)
    if mode == records.SENSOR_PENDING:
        raise AppError(VALIDATION_ERROR, "sensorMode must be DEVICE or VIRTUAL")
    if bollard.sensorMode == records.SENSOR_DEVICE:
        raise AppError(
            SENSOR_ALREADY_BOUND,
            f"bollard {bollard_id} is already bound to sensor {bollard.sensorId}; "
            f"sensor provisioning is one-time",
            409,
        )
    if bollard.sensorMode == records.SENSOR_VIRTUAL and mode == records.SENSOR_VIRTUAL:
        raise AppError(
            SENSOR_ALREADY_BOUND,
            f"bollard {bollard_id} already runs in VIRTUAL mode; "
            f"only a VIRTUAL→DEVICE upgrade is allowed",
            409,
        )
    bollard.sensorMode = mode
    bollard.sensorId = sensor_id
    bollard.sensorBoundAt = utcnow_iso()
    bollard.updatedAt = bollard.sensorBoundAt
    repo.put_bollard(bollard)
    return bollard.to_dict()


def update_bollard(repo, bollard_id: str, body: dict) -> dict:
    bollard = repo.get_bollard(bollard_id)
    if bollard is None:
        raise AppError(BOLLARD_NOT_FOUND, f"bollardId {bollard_id} was not found", 404)
    for key in ("siteId", "berthId", "label"):
        if key in body:
            setattr(bollard, key, body[key])
    if "positionM" in body:
        bollard.positionM = float(body["positionM"])
    if "twinSlot" in body:
        bollard.twinSlot = _optint(body["twinSlot"])
    bollard.updatedAt = utcnow_iso()
    repo.put_bollard(bollard)
    return bollard.to_dict()


def delete_bollard(repo, bollard_id: str) -> dict:
    # A bollard is a sensor's permanent home: deleting one that still carries
    # lines would leave dangling bollardId references, so refuse until the
    # operator remaps or deletes those lines.
    holders = [l.lineId for l in repo.list_lines() if l.bollardId == bollard_id]
    if holders:
        raise AppError(
            BOLLARD_IN_USE,
            f"bollard {bollard_id} still carries line(s) {', '.join(sorted(holders))}; "
            f"remap or delete them first",
            409,
        )
    if not repo.delete_bollard(bollard_id):
        raise AppError(BOLLARD_NOT_FOUND, f"bollardId {bollard_id} was not found", 404)
    return {"deleted": True, "bollardId": bollard_id}


# --- berthing workflow ---------------------------------------------------------
# Sensors stay on shore bollards; a vessel is only *associated* with lines for
# the duration of its berthing. These two commands are the whole operator
# workflow: berth = one click to attach, depart = one click to release.
def berth_vessel(repo, vessel_id: str, body: dict) -> dict:
    """Attach a vessel to its mooring lines for this berthing session.

    ``bollardIds`` (optional) pins the exact bollards holding the lines.
    Otherwise every unassigned line on the vessel's berth is attached — the
    "auto by berth window" behaviour an AIS/Port-MIS integration would drive.
    """
    vessel = repo.get_vessel(vessel_id)
    if vessel is None:
        raise AppError(VESSEL_NOT_FOUND, f"vesselId {vessel_id} was not found", 404)
    body = body or {}
    berth_id = body.get("berthId") or vessel.berthId
    if not berth_id:
        raise AppError(VALIDATION_ERROR, "vessel has no berthId; pass berthId in the body")

    bollard_ids = body.get("bollardIds")
    if bollard_ids is not None and not isinstance(bollard_ids, list):
        raise AppError(VALIDATION_ERROR, "bollardIds must be a list of bollard ids")

    # Two passes — validate everything first, then mutate — so a conflict on
    # one line cannot leave a half-attached berthing behind.
    targets: list = []
    for line in repo.list_lines():
        if bollard_ids is not None:
            hit = line.bollardId in bollard_ids
        else:
            hit = line.berthId == berth_id and line.vesselId is None
        if not hit:
            continue
        if line.vesselId not in (None, vessel_id):
            raise AppError(
                ALREADY_EXISTS,
                f"line {line.lineId} is moored to vessel {line.vesselId}",
                409,
            )
        targets.append(line)

    attached: list[str] = []
    for line in targets:
        line.vesselId = vessel_id
        line.updatedAt = utcnow_iso()
        repo.upsert_line_status(line)
        attached.append(line.lineId)

    vessel.berthId = berth_id
    vessel.status = "BERTHED"
    vessel.updatedAt = utcnow_iso()
    repo.put_vessel(vessel)
    return {"vessel": vessel.to_dict(), "attachedLineIds": attached}


def depart_vessel(repo, vessel_id: str) -> dict:
    """End the berthing session: release all lines and mark the vessel departed."""
    vessel = repo.get_vessel(vessel_id)
    if vessel is None:
        raise AppError(VESSEL_NOT_FOUND, f"vesselId {vessel_id} was not found", 404)

    released: list[str] = []
    for line in repo.list_lines():
        if line.vesselId != vessel_id:
            continue
        # Line goes slack/unmoored → clear the vessel and reset risk to NORMAL.
        line.vesselId = None
        line.riskLevel = records.NORMAL
        line.riskScore = 0.0
        line.updatedAt = utcnow_iso()
        repo.upsert_line_status(line)
        released.append(line.lineId)

    vessel.status = "DEPARTED"
    vessel.updatedAt = utcnow_iso()
    repo.put_vessel(vessel)
    return {"vessel": vessel.to_dict(), "releasedLineIds": released}
