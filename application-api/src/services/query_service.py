"""Read-side services backing the REST API.

Per the contract, query/command REST paths respond from the repository
(DynamoDB) only - they never call IoT or ML services directly.
"""
from __future__ import annotations

from typing import Optional

from clients import iot_client
from common.errors import (
    AppError,
    ALERT_NOT_FOUND,
    BOLLARD_NOT_FOUND,
    LINE_NOT_FOUND,
    SMS_RECIPIENT_NOT_FOUND,
    VESSEL_NOT_FOUND,
)
from common.ids import new_event_id, new_trace_id, utcnow_iso
from models import contracts, records
from models.records import EventRecord
from services import alert_service, guidance_service, piezo_adapter, realtime, snapback_service


def list_lines(repo) -> list[dict]:
    return [line.to_dict() for line in repo.list_lines()]


def get_line(repo, line_id: str) -> dict:
    line = repo.get_line(line_id)
    if line is None:
        raise AppError(LINE_NOT_FOUND, f"lineId {line_id} was not found", 404)
    return line.to_dict()


def list_events(
    repo,
    line_id: Optional[str] = None,
    risk_level: Optional[str] = None,
    limit: int = 50,
) -> list[dict]:
    if risk_level and risk_level not in (*records.RISK_LEVELS, "ABNORMAL"):
        raise AppError("VALIDATION_ERROR", f"invalid riskLevel {risk_level!r}")
    return [e.to_dict() for e in repo.list_events(line_id, risk_level, limit)]


def get_event(repo, event_id: str) -> dict:
    event = repo.get_event(event_id)
    if event is None:
        raise AppError("EVENT_NOT_FOUND", f"eventId {event_id} was not found", 404)
    return event.to_dict()


def ack_event(repo, event_id: str) -> dict:
    return repo.ack_event(event_id).to_dict()


def dashboard_summary(repo) -> dict:
    summary = repo.summary()
    summary["recentEvents"] = [e.to_dict() for e in repo.list_events(limit=5)]
    return summary


def list_alerts(repo, limit: int = 50) -> list[dict]:
    return [a.to_dict() for a in repo.list_alerts(limit)]


def get_alert(repo, alert_id: str) -> dict:
    alert = repo.get_alert(alert_id)
    if alert is None:
        raise AppError(ALERT_NOT_FOUND, f"alertId {alert_id} was not found", 404)
    return alert.to_dict()


def get_piezo_bands(repo) -> dict:
    """Effective severity bands (operator override or env defaults)."""
    bands = piezo_adapter.band_settings(repo)
    stored = repo.get_setting(piezo_adapter.BAND_SETTING_ID) or {}
    bands["updatedAt"] = stored.get("updatedAt")
    return bands


def list_sms_recipients(repo) -> list[dict]:
    return [r.to_dict() for r in repo.list_sms_recipients()]


def get_sms_recipient(repo, recipient_id: str) -> dict:
    recipient = repo.get_sms_recipient(recipient_id)
    if recipient is None:
        raise AppError(
            SMS_RECIPIENT_NOT_FOUND,
            f"recipientId {recipient_id} was not found",
            404,
        )
    return recipient.to_dict()


def list_vessels(repo) -> list[dict]:
    return [v.to_dict() for v in repo.list_vessels()]


def get_vessel(repo, vessel_id: str) -> dict:
    vessel = repo.get_vessel(vessel_id)
    if vessel is None:
        raise AppError(VESSEL_NOT_FOUND, f"vesselId {vessel_id} was not found", 404)
    return vessel.to_dict()


def list_bollards(repo) -> list[dict]:
    return [b.to_dict() for b in repo.list_bollards()]


def get_bollard(repo, bollard_id: str) -> dict:
    bollard = repo.get_bollard(bollard_id)
    if bollard is None:
        raise AppError(BOLLARD_NOT_FOUND, f"bollardId {bollard_id} was not found", 404)
    return bollard.to_dict()


def list_sensors(repo) -> list[dict]:
    """List assignable piezo sensors from AWS IoT Core.

    Mooring-line records are joined only to annotate current ownership. They
    are deliberately not used as the inventory source because legacy/manual
    ids must never appear as available hardware in the administrator picker.
    """
    owners = {
        line.sensorId.strip().lower(): line
        for line in repo.list_lines()
        if line.sensorMode == records.SENSOR_DEVICE and line.sensorId
    }
    bollards = {b.bollardId: b for b in repo.list_bollards()}
    result = []
    for sensor in iot_client.list_piezo_sensors():
        owner = owners.get(sensor["sensorId"].strip().lower())
        bollard = bollards.get(owner.bollardId) if owner and owner.bollardId else None
        tracked_connectivity = None
        if owner and owner.lastSeenAt:
            tracked_connectivity = "CONNECTED" if owner.deviceOnline else "DISCONNECTED"
        result.append(
            {
                **sensor,
                "connectivityStatus": tracked_connectivity or sensor["connectivityStatus"],
                "lastSeenAt": owner.lastSeenAt if owner else None,
                "assignedLineId": owner.lineId if owner else None,
                "assignedBollardId": owner.bollardId if owner else None,
                "assignedBollardLabel": ((bollard.label or bollard.bollardId) if bollard else None),
                "assignedVesselId": owner.vesselId if owner else None,
                "assignedBerthId": owner.berthId if owner else None,
                "available": owner is None,
            }
        )
    return result


def send_test_alert(
    repo,
    line_id: Optional[str] = None,
    risk_level: str = records.DANGER,
) -> dict:
    """Run a mock CAUTION/DANGER through RAG guidance, WS, email and SMS paths."""
    if risk_level not in (records.CAUTION, records.DANGER):
        raise AppError("VALIDATION_ERROR", "test riskLevel must be CAUTION or DANGER")
    lines = repo.list_lines()
    if line_id:
        target = repo.get_line(line_id)
        if target is None:
            raise AppError(LINE_NOT_FOUND, f"lineId {line_id} was not found", 404)
    elif lines:
        target = lines[0]
    else:
        raise AppError(LINE_NOT_FOUND, "no lines available for a test alert", 404)

    now = utcnow_iso()
    danger = risk_level == records.DANGER
    risk_score = 0.9215 if danger else 0.5086
    structural_freq_hz = 30.8 if danger else 23.5
    event = EventRecord(
        eventId=new_event_id(),
        traceId=new_trace_id(),
        lineId=target.lineId,
        siteId=target.siteId,
        berthId=target.berthId,
        riskLevel=risk_level,
        riskScore=risk_score,
        classProbabilities={
            records.NORMAL: 0.0,
            records.CAUTION: 0.0 if danger else 1.0,
            records.DANGER: 1.0 if danger else 0.0,
        },
        modelVersion="mock-alert-v1+piezo-frequency-policy-v1",
        occurredAt=now,
        createdAt=now,
        features={
            "amplitudeDbAe": 91.99 if danger else 70.94,
            "freqLowKhz": 25.37 if danger else 22.07,
            "freqHighKhz": 198.33 if danger else 163.23,
            "durationMs": 3.55 if danger else 2.23,
            "hitCount": 26 if danger else 15,
            "snrDb": 57.6 if danger else 34.48,
            "signalType": "High amplitude" if danger else "Medium amplitude",
        },
        context={
            "ambientNoiseDb": 40.0,
            "rainMmh": 0.0,
            "windMps": 0.0,
            "craneActive": 0,
            "sensorKind": "piezo",
            "structuralFreqHz": structural_freq_hz,
            "loadRatio": risk_score,
            "mockEvent": True,
        },
    )
    if risk_level == records.DANGER:
        event.snapbackZone = snapback_service.compute_zone(target, 168, event.riskScore)
    event.responseGuidance = guidance_service.generate(event, target)
    event.responseGuidance["guidance"]["headline"] = (
        "[TEST] " + event.responseGuidance["guidance"]["headline"]
    )[:90]
    event.alertMessage = event.responseGuidance["guidance"]["headline"]
    repo.put_event(event)

    realtime.push(
        repo,
        contracts.build_ws_message(
            contracts.WS_RISK_DANGER if risk_level == records.DANGER else contracts.WS_RISK_CAUTION,
            event.traceId,
            {
                "lineId": target.lineId,
                "riskLevel": risk_level,
                "riskScore": event.riskScore,
                "lastEventId": event.eventId,
                "occurredAt": now,
                "snapbackZone": event.snapbackZone.to_dict() if event.snapbackZone else None,
                "alertMessage": event.alertMessage,
                "responseGuidance": event.responseGuidance,
            },
            now,
        ),
    )
    alert = alert_service.dispatch(repo, event, target)
    return {
        "event": event.to_dict(),
        "alert": alert.to_dict() if alert else None,
    }
