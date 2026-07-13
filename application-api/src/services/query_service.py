"""Read-side services backing the REST API.

Per the contract, query/command REST paths respond from the repository
(DynamoDB) only - they never call IoT or ML services directly.
"""
from __future__ import annotations

from typing import Optional

from clients import iot_client, sns_client
from common.errors import (
    AppError,
    ALERT_NOT_FOUND,
    BOLLARD_NOT_FOUND,
    LINE_NOT_FOUND,
    SMS_RECIPIENT_NOT_FOUND,
    VESSEL_NOT_FOUND,
)
from common.ids import new_alert_id, utcnow_iso
from models import contracts, records
from models.records import AlertRecord
from services import realtime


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
    if risk_level and risk_level not in records.RISK_LEVELS:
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
        result.append(
            {
                **sensor,
                "assignedLineId": owner.lineId if owner else None,
                "assignedBollardId": owner.bollardId if owner else None,
                "assignedBollardLabel": ((bollard.label or bollard.bollardId) if bollard else None),
                "assignedVesselId": owner.vesselId if owner else None,
                "assignedBerthId": owner.berthId if owner else None,
                "available": owner is None,
            }
        )
    return result


def send_test_alert(repo, line_id: Optional[str] = None) -> dict:
    """Create a synthetic test alert (POST /v1/alerts/test).

    Publishes to SNS and broadcasts an ``alert.sent`` message without running
    the ML pipeline, so operators can verify the notification path end-to-end.
    """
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
    message = f"[TEST] {target.lineId} 경보 발송 테스트입니다. 실제 대피 상황이 아닙니다."
    message_id = sns_client.publish(subject=f"[AE-Sentinel][TEST] {target.lineId}", message=message)

    alert = AlertRecord(
        alertId=new_alert_id(),
        eventId=f"test-{message_id}",
        lineId=target.lineId,
        riskLevel=records.DANGER,
        message=message,
        channel="TEST",
        sentAt=now,
        traceId=f"trc-test-{message_id}",
        messageId=message_id,
    )
    repo.put_alert(alert)

    realtime.push(
        repo,
        contracts.build_ws_message(
            contracts.WS_ALERT_SENT,
            alert.traceId,
            {
                "lineId": target.lineId,
                "riskLevel": records.DANGER,
                "riskScore": target.riskScore,
                "alertMessage": message,
            },
            now,
        ),
    )
    return alert.to_dict()
