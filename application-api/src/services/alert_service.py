"""Backend-owned email/SMS alert dispatch for CAUTION and DANGER events."""
from __future__ import annotations

import logging

from clients import sns_client
from common.ids import new_alert_id, utcnow_iso
from models import contracts
from models.records import AlertRecord, EventRecord, LineStatus, SmsRecipientRecord
from services import realtime

log = logging.getLogger(__name__)


def _recipient_matches(recipient: SmsRecipientRecord, event: EventRecord) -> bool:
    if not recipient.enabled or not recipient.smsOptIn:
        return False
    if recipient.siteId and recipient.siteId != event.siteId:
        return False
    if recipient.berthId and recipient.berthId != event.berthId:
        return False
    return True


def _dispatch_sms_recipients(repo, event: EventRecord, message: str) -> int:
    sent = 0
    now = utcnow_iso()
    for recipient in repo.list_sms_recipients():
        if not _recipient_matches(recipient, event):
            continue
        try:
            sns_client.publish_sms(recipient.phoneNumber, message)
            recipient.lastNotifiedAt = now
            recipient.updatedAt = now
            repo.put_sms_recipient(recipient)
            sent += 1
        except Exception:  # noqa: BLE001
            log.exception(
                "failed to send SMS alert for event %s to recipient %s",
                event.eventId,
                recipient.recipientId,
            )
    return sent


def _guidance(event: EventRecord) -> dict:
    envelope = event.responseGuidance or {}
    value = envelope.get("guidance") if isinstance(envelope, dict) else None
    return value if isinstance(value, dict) else {}


def _email_message(event: EventRecord) -> str:
    guidance = _guidance(event)
    headline = str(guidance.get("headline") or event.alertMessage or f"{event.lineId} {event.riskLevel}")
    lines = [f"[{event.riskLevel}] {headline}", "", str(guidance.get("situation") or "")]
    immediate = guidance.get("immediateActions") or []
    followup = guidance.get("followupActions") or []
    citations = guidance.get("citations") or []
    if immediate:
        lines.extend(["", "[즉시 조치]", *(f"- {item}" for item in immediate)])
    if followup:
        lines.extend(["", "[후속 조치]", *(f"- {item}" for item in followup)])
    if citations:
        lines.extend(["", "[근거]", *(f"- {item}" for item in citations)])
    return "\n".join(line for line in lines if line is not None).strip()


def _sms_message(event: EventRecord) -> str:
    guidance = _guidance(event)
    headline = str(guidance.get("headline") or event.alertMessage or f"{event.lineId} {event.riskLevel}")
    actions = guidance.get("immediateActions") or []
    suffix = f" / 즉시: {'; '.join(str(item) for item in actions[:2])}" if actions else ""
    return f"[AE-Sentinel][{event.riskLevel}] {headline}{suffix}"[:500]


def dispatch(repo, event: EventRecord, line: LineStatus) -> AlertRecord | None:
    """Send one manager alert for a CAUTION/DANGER event.

    Returns ``None`` when an alert for this event was already sent (dedup).
    """
    if repo.has_alert_for_event(event.eventId):
        log.info("alert already sent for event %s, skipping", event.eventId)
        return None

    del line  # kept in the signature for compatibility with existing callers
    message = _email_message(event)
    sms_message = _sms_message(event)

    message_id = sns_client.publish(
        subject=f"[AE-Sentinel] {event.lineId} {event.riskLevel}",
        message=message,
    )
    sms_count = _dispatch_sms_recipients(repo, event, sms_message)

    alert = AlertRecord(
        alertId=new_alert_id(),
        eventId=event.eventId,
        lineId=event.lineId,
        riskLevel=event.riskLevel,
        message=message,
        channel="SNS_EMAIL+SMS",
        sentAt=utcnow_iso(),
        traceId=event.traceId,
        messageId=message_id,
        smsRecipientCount=sms_count,
    )
    repo.put_alert(alert)

    # Persist the phrasing on the event so the dashboard can show it.
    event.alertMessage = str(_guidance(event).get("headline") or message)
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
                "alertMessage": event.alertMessage,
                "responseGuidance": event.responseGuidance,
                "smsRecipientCount": sms_count,
            },
            utcnow_iso(),
        ),
    )
    return alert
