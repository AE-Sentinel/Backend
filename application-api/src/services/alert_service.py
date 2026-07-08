"""Alert dispatch (the Alert Lambda's core responsibility).

On a DANGER event: phrase the alert via Bedrock (or a template), publish to SNS
for field workers, persist the alert history, and broadcast an ``alert.sent``
WebSocket message. Alerts are de-duplicated per eventId.
"""
from __future__ import annotations

import logging

from clients import bedrock_client, sns_client
from common.ids import new_alert_id, utcnow_iso
from models import contracts
from models.records import AlertRecord, EventRecord, LineStatus
from services import realtime

log = logging.getLogger(__name__)


def dispatch(repo, event: EventRecord, line: LineStatus) -> AlertRecord | None:
    """Send an evacuation alert for a DANGER event. Returns the AlertRecord.

    Returns ``None`` when an alert for this event was already sent (dedup).
    """
    if repo.has_alert_for_event(event.eventId):
        log.info("alert already sent for event %s, skipping", event.eventId)
        return None

    radius = event.snapbackZone.radiusMeters if event.snapbackZone else 0.0
    message = bedrock_client.generate_alert_message(event.lineId, event.riskLevel, radius)

    message_id = sns_client.publish(
        subject=f"[AE-Sentinel] {event.lineId} {event.riskLevel}",
        message=message,
    )

    alert = AlertRecord(
        alertId=new_alert_id(),
        eventId=event.eventId,
        lineId=event.lineId,
        riskLevel=event.riskLevel,
        message=message,
        channel="SNS",
        sentAt=utcnow_iso(),
        traceId=event.traceId,
        messageId=message_id,
    )
    repo.put_alert(alert)

    # Persist the phrasing on the event so the dashboard can show it.
    event.alertMessage = message
    repo.put_event(event)

    realtime.push(
        repo,
        contracts.build_ws_message(
            contracts.WS_ALERT_SENT,
            event.traceId,
            {
                "lineId": event.lineId,
                "riskLevel": event.riskLevel,
                "riskScore": event.riskScore,
                "alertMessage": message,
            },
            utcnow_iso(),
        ),
    )
    return alert
