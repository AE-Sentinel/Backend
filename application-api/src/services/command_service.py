"""Write-side services for admin/manual CRUD on lines, events and alerts.

These back the REST create/update/delete routes. They operate on the repository
only and do NOT run the ML pipeline (use the ingestion path for real inference).
"""
from __future__ import annotations

import math
from typing import Optional

from common.errors import (
    AppError,
    ALERT_NOT_FOUND,
    ALREADY_EXISTS,
    BOLLARD_FULL,
    BOLLARD_IN_USE,
    BOLLARD_NOT_FOUND,
    EVENT_NOT_FOUND,
    LINE_MOORED,
    LINE_NOT_FOUND,
    SENSOR_ALREADY_BOUND,
    SENSOR_IN_USE,
    SMS_RECIPIENT_NOT_FOUND,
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
    SmsRecipientRecord,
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


def _validate_workflow_status(status: str) -> None:
    if status not in records.WORKFLOW_STATUSES:
        allowed = "|".join(records.WORKFLOW_STATUSES)
        raise AppError(VALIDATION_ERROR, f"invalid workflowStatus {status!r} ({allowed})")


def _phone_number(raw: str) -> str:
    value = (raw or "").strip()
    if not value.startswith("+") or not value[1:].isdigit() or len(value) < 8:
        raise AppError(VALIDATION_ERROR, "phoneNumber must be E.164 format, e.g. +821012345678")
    return value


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
    """Validate a line's quay attachment point and two-line safety limit."""
    if not bollard_id:
        return None
    bollard = repo.get_bollard(bollard_id)
    if bollard is None:
        raise AppError(BOLLARD_NOT_FOUND, f"bollardId {bollard_id} was not found", 404)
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
    mode, sensor_id = _sensor_binding(body)
    _assert_sensor_id_available(repo, sensor_id)
    now = utcnow_iso()
    line = LineStatus(
        lineId=line_id,
        siteId=body["siteId"],
        berthId=body["berthId"],
        riskLevel=risk,
        riskScore=risk_score,
        updatedAt=now,
        layout=_layout(body.get("layout")),
        lastEventId=body.get("lastEventId"),
        snapbackZone=_parse_zone(body.get("snapbackZone")),
        # Binding proves ownership, not connectivity. The first accepted IoT
        # event flips deviceOnline to true in inference_service.
        deviceOnline=(bool(body.get("deviceOnline", False)) if mode != records.SENSOR_PENDING else False),
        lastSeenAt=None,
        lastMeasurementAt=None,
        sensorMode=mode,
        sensorId=sensor_id,
        sensorBoundAt=now if mode != records.SENSOR_PENDING else None,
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
    if line.sensorMode == records.SENSOR_PENDING:
        line.deviceOnline = False
        line.lastSeenAt = None
    line.updatedAt = utcnow_iso()
    repo.upsert_line_status(line)
    return line.to_dict()


def delete_line(repo, line_id: str) -> dict:
    if not repo.delete_line(line_id):
        raise AppError(LINE_NOT_FOUND, f"lineId {line_id} was not found", 404)
    return {"deleted": True, "lineId": line_id}


def provision_line_sensor(repo, line_id: str, body: dict) -> dict:
    """Bind one physical piezo sensor to one mooring line.

    PENDING → DEVICE(sensorId required) or VIRTUAL.  The only later transition
    is VIRTUAL → DEVICE; DEVICE ownership is final so events always retain an
    unambiguous sensor-to-line identity.
    """
    line = repo.get_line(line_id)
    if line is None:
        raise AppError(LINE_NOT_FOUND, f"lineId {line_id} was not found", 404)
    body = body or {}
    if not body.get("sensorMode"):
        raise AppError(VALIDATION_ERROR, "sensorMode is required (DEVICE|VIRTUAL)")
    mode, sensor_id = _sensor_binding(body)
    if mode == records.SENSOR_PENDING:
        raise AppError(VALIDATION_ERROR, "sensorMode must be DEVICE or VIRTUAL")
    if line.sensorMode == records.SENSOR_DEVICE:
        raise AppError(
            SENSOR_ALREADY_BOUND,
            f"line {line_id} is already bound to sensor {line.sensorId}; "
            f"sensor provisioning is one-time",
            409,
        )
    if line.sensorMode == records.SENSOR_VIRTUAL and mode == records.SENSOR_VIRTUAL:
        raise AppError(
            SENSOR_ALREADY_BOUND,
            f"line {line_id} already runs in VIRTUAL mode; only a "
            f"VIRTUAL→DEVICE upgrade is allowed",
            409,
        )
    _assert_sensor_id_available(repo, sensor_id, skip_line_id=line_id)
    line.sensorMode = mode
    line.sensorId = sensor_id
    line.sensorBoundAt = utcnow_iso()
    line.deviceOnline = False
    line.lastSeenAt = None
    line.lastMeasurementAt = None
    line.updatedAt = line.sensorBoundAt
    repo.upsert_line_status(line)
    return line.to_dict()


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
        responseGuidance=body.get("responseGuidance"),
        acknowledged=bool(body.get("acknowledged", False)),
        workflowStatus=body.get("workflowStatus") or records.WORKFLOW_NEW,
        workflowUpdatedAt=now if body.get("workflowStatus") else None,
        workflowNote=body.get("workflowNote") or None,
        handledBy=body.get("handledBy") or None,
    )
    _validate_workflow_status(event.workflowStatus)
    if event.workflowStatus != records.WORKFLOW_NEW:
        event.acknowledged = True
        event.acknowledgedAt = now
        event.workflowUpdatedAt = event.workflowUpdatedAt or now
    if event.acknowledged and event.workflowStatus == records.WORKFLOW_NEW:
        event.workflowStatus = records.WORKFLOW_ACKNOWLEDGED
        event.workflowUpdatedAt = now
        event.acknowledgedAt = now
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
    if "responseGuidance" in body:
        event.responseGuidance = body["responseGuidance"] or None
    if "snapbackZone" in body:
        event.snapbackZone = _parse_zone(body["snapbackZone"])
    if "acknowledged" in body:
        event.acknowledged = bool(body["acknowledged"])
        event.acknowledgedAt = utcnow_iso() if event.acknowledged else None
        if event.acknowledged:
            event.workflowStatus = records.WORKFLOW_ACKNOWLEDGED
            event.workflowUpdatedAt = event.acknowledgedAt
        elif event.workflowStatus == records.WORKFLOW_ACKNOWLEDGED:
            event.workflowStatus = records.WORKFLOW_NEW
            event.workflowUpdatedAt = utcnow_iso()
    if "workflowStatus" in body:
        status = body["workflowStatus"]
        _validate_workflow_status(status)
        now = utcnow_iso()
        event.workflowStatus = status
        event.workflowUpdatedAt = now
        if status != records.WORKFLOW_NEW:
            event.acknowledged = True
            event.acknowledgedAt = event.acknowledgedAt or now
        if status == records.WORKFLOW_NEW:
            event.acknowledged = False
            event.acknowledgedAt = None
        if "workflowNote" not in body and status in (records.WORKFLOW_RESOLVED, records.WORKFLOW_FALSE_POSITIVE):
            event.workflowNote = event.workflowNote or ""
    if "workflowNote" in body:
        event.workflowNote = body["workflowNote"] or None
        event.workflowUpdatedAt = utcnow_iso()
    if "handledBy" in body:
        event.handledBy = body["handledBy"] or None
        event.workflowUpdatedAt = utcnow_iso()
    repo.put_event(event)
    return event.to_dict()


def update_event_workflow(repo, event_id: str, body: dict) -> dict:
    body = body or {}
    _require(body, ["workflowStatus"])
    return update_event(
        repo,
        event_id,
        {
            "workflowStatus": body["workflowStatus"],
            "workflowNote": body.get("workflowNote"),
            "handledBy": body.get("handledBy"),
        },
    )


def delete_event(repo, event_id: str) -> dict:
    if not repo.delete_event(event_id):
        raise AppError(EVENT_NOT_FOUND, f"eventId {event_id} was not found", 404)
    return {"deleted": True, "eventId": event_id}


# --- alerts ------------------------------------------------------------------
def delete_alert(repo, alert_id: str) -> dict:
    if not repo.delete_alert(alert_id):
        raise AppError(ALERT_NOT_FOUND, f"alertId {alert_id} was not found", 404)
    return {"deleted": True, "alertId": alert_id}


# --- SMS recipients ----------------------------------------------------------
def create_sms_recipient(repo, body: dict) -> dict:
    _require(body, ["name", "phoneNumber"])
    recipient_id = body.get("recipientId") or new_id("sms-recipient")
    if repo.get_sms_recipient(recipient_id) is not None:
        raise AppError(ALREADY_EXISTS, f"recipientId {recipient_id} already exists", 409)
    now = utcnow_iso()
    recipient = SmsRecipientRecord(
        recipientId=recipient_id,
        name=body["name"].strip(),
        phoneNumber=_phone_number(body["phoneNumber"]),
        siteId=(body.get("siteId") or "").strip() or None,
        berthId=(body.get("berthId") or "").strip() or None,
        role=(body.get("role") or "").strip() or None,
        enabled=bool(body.get("enabled", True)),
        smsOptIn=bool(body.get("smsOptIn", True)),
        notes=(body.get("notes") or "").strip() or None,
        createdAt=now,
        updatedAt=now,
    )
    repo.put_sms_recipient(recipient)
    return recipient.to_dict()


def update_sms_recipient(repo, recipient_id: str, body: dict) -> dict:
    recipient = repo.get_sms_recipient(recipient_id)
    if recipient is None:
        raise AppError(
            SMS_RECIPIENT_NOT_FOUND,
            f"recipientId {recipient_id} was not found",
            404,
        )
    for key in ("name", "siteId", "berthId", "role", "notes"):
        if key in body:
            setattr(recipient, key, (body[key] or "").strip() or None)
    if "name" in body and not recipient.name:
        raise AppError(VALIDATION_ERROR, "name is required")
    if "phoneNumber" in body:
        recipient.phoneNumber = _phone_number(body["phoneNumber"])
    if "enabled" in body:
        recipient.enabled = bool(body["enabled"])
    if "smsOptIn" in body:
        recipient.smsOptIn = bool(body["smsOptIn"])
    recipient.updatedAt = utcnow_iso()
    repo.put_sms_recipient(recipient)
    return recipient.to_dict()


def update_piezo_bands(repo, body: dict) -> dict:
    """Persist operator-tuned severity bands (applies to new readings at once).

    Bands: f < minActiveHz → idle telemetry; < normalMaxHz → NORMAL;
    < cautionMaxHz → CAUTION; otherwise DANGER.
    """
    from services import piezo_adapter, query_service

    if not isinstance(body, dict):
        raise AppError(VALIDATION_ERROR, "body must be a JSON object")
    current = piezo_adapter.band_settings(repo)
    proposed = dict(current)
    for key in piezo_adapter.BAND_KEYS:
        if key not in body:
            continue
        value = body[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AppError(VALIDATION_ERROR, f"{key} must be a number")
        value = float(value)
        if not math.isfinite(value) or value < 0:
            raise AppError(VALIDATION_ERROR, f"{key} must be a finite number of at least 0")
        proposed[key] = value
    if not (proposed["minActiveHz"] <= proposed["normalMaxHz"] <= proposed["cautionMaxHz"]):
        raise AppError(
            VALIDATION_ERROR,
            "bands must satisfy minActiveHz <= normalMaxHz <= cautionMaxHz",
        )
    if proposed["cautionMaxHz"] <= 0:
        raise AppError(VALIDATION_ERROR, "cautionMaxHz must be greater than 0")
    proposed["updatedAt"] = utcnow_iso()
    repo.put_setting(piezo_adapter.BAND_SETTING_ID, proposed)
    return query_service.get_piezo_bands(repo)


def delete_sms_recipient(repo, recipient_id: str) -> dict:
    if not repo.delete_sms_recipient(recipient_id):
        raise AppError(
            SMS_RECIPIENT_NOT_FOUND,
            f"recipientId {recipient_id} was not found",
            404,
        )
    return {"deleted": True, "recipientId": recipient_id}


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
        callSign=(body.get("callSign") or "").strip() or None,
        nationality=body.get("nationality") or None,
        grossTonnage=_optnum(body.get("grossTonnage")),
        portCallArrivedAt=body.get("portCallArrivedAt") or None,
    )
    repo.put_vessel(vessel)
    return vessel.to_dict()


def update_vessel(repo, vessel_id: str, body: dict) -> dict:
    vessel = repo.get_vessel(vessel_id)
    if vessel is None:
        raise AppError(VESSEL_NOT_FOUND, f"vesselId {vessel_id} was not found", 404)
    for key in ("name", "siteId", "berthId", "imo", "vesselType", "status", "callSign", "nationality", "portCallArrivedAt"):
        if key in body:
            setattr(vessel, key, body[key])
    for key in ("lengthOverallM", "lat", "lon", "grossTonnage"):
        if key in body:
            setattr(vessel, key, _optnum(body[key]))
    vessel.updatedAt = utcnow_iso()
    repo.put_vessel(vessel)
    return vessel.to_dict()


def delete_vessel(repo, vessel_id: str) -> dict:
    if not repo.delete_vessel(vessel_id):
        raise AppError(VESSEL_NOT_FOUND, f"vesselId {vessel_id} was not found", 404)
    return {"deleted": True, "vesselId": vessel_id}


# --- sensor helpers (sensors are owned by individual mooring lines) -----------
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


def _assert_sensor_id_available(
    repo,
    sensor_id: Optional[str],
    *,
    skip_line_id: Optional[str] = None,
) -> None:
    """Reject a DEVICE sensor id that is already bound to another line."""
    if not sensor_id:
        return
    wanted = sensor_id.strip().lower()
    if not wanted:
        return
    for other in repo.list_lines():
        if other.lineId == skip_line_id:
            continue
        if other.sensorMode != records.SENSOR_DEVICE or not other.sensorId:
            continue
        if other.sensorId.strip().lower() != wanted:
            continue
        raise AppError(
            SENSOR_IN_USE,
            f"sensorId {sensor_id} is already bound to mooring line "
            f"{other.lineId} ({other.berthId})",
            409,
        )


# --- bollards (fixed shore attachment assets; no sensor ownership) -----------
def create_bollard(repo, body: dict) -> dict:
    _require(body, ["siteId", "berthId"])
    bollard_id = body.get("bollardId") or new_id("bollard")
    if repo.get_bollard(bollard_id) is not None:
        raise AppError(ALREADY_EXISTS, f"bollardId {bollard_id} already exists", 409)
    now = utcnow_iso()
    bollard = BollardRecord(
        bollardId=bollard_id,
        siteId=body["siteId"],
        berthId=body["berthId"],
        positionM=float(body.get("positionM", 0.0)),
        createdAt=now,
        updatedAt=now,
        label=body.get("label") or None,
        twinSlot=_optint(body.get("twinSlot")),
    )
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
    # A bollard is a fixed attachment location. Deleting one that still carries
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
# Sensors stay on their individual mooring lines; a vessel is only *associated*
# with lines for the duration of its berthing. These two commands are the whole operator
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
    vessel.portMisDepartedAt = None  # the operator handled the Port-MIS departure notice
    vessel.updatedAt = utcnow_iso()
    repo.put_vessel(vessel)
    return {"vessel": vessel.to_dict(), "releasedLineIds": released}
