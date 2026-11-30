"""Backend-owned email/SMS alert dispatch for CAUTION and DANGER events."""
from __future__ import annotations

import logging

from clients import sns_client
from common.ids import new_alert_id, utcnow_iso
from models import contracts
from models.records import AlertRecord, EventRecord, LineStatus, SmsRecipientRecord
from services import realtime

log = logging.getLogger(__name__)


def _recipient_matches(recipient: SmsRecipientRecord, event) -> bool:
    """``event`` is anything with siteId/berthId (an EventRecord or a LineStatus)."""
    if not recipient.enabled or not recipient.smsOptIn:
        return False
    if recipient.siteId and recipient.siteId != event.siteId:
        return False
    if recipient.berthId and recipient.berthId != event.berthId:
        return False
    return True


def _dispatch_sms_recipients(repo, event, message: str) -> int:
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
                "failed to send SMS alert for %s to recipient %s",
                getattr(event, "eventId", None) or getattr(event, "lineId", "?"),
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


TENSION_METHOD = "복합센서 임계값 경고"


def dispatch_tension(repo, line: LineStatus, tension: dict, trace_id: str) -> AlertRecord:
    """Email (SNS topic) + SMS for a load-cell alarm onset. Not an AI event:
    nothing is written to the events table, only the alert delivery record."""
    channel, change = tension.get("channel"), tension.get("change")
    on, off = tension.get("onCount"), tension.get("offCount")
    fmt = lambda v: "—" if v is None else f"{v:,}"  # noqa: E731
    relay = "ON" if tension.get("relay") else "OFF"
    email = "\n".join([
        f"[{TENSION_METHOD}] 센서 {channel} · 계류삭 {line.lineId}",
        f"선박 {line.vesselId or '-'} · 선석 {line.berthId}",
        f"변화량 {fmt(change)} ADC count (켜짐 기준 {fmt(on)}, 해제 기준 {fmt(off)})",
        f"경광등 릴레이 출력 {relay}",
        f"측정 시각 {tension.get('observedAt')}",
        "",
        "값은 영점 대비 ADC count 변화량이며 실제 장력(N)이나 AI 파단 확률이 아닙니다.",
        "현장에서 계류삭 상태를 확인하고 위험 반경 밖으로 인원을 대피시키십시오.",
    ])
    sms = f"[AE-Sentinel] 복합센서 경고 센서{channel} {line.lineId} {fmt(change)}count"
    message_id = sns_client.publish(subject=f"[AE-Sentinel] 복합센서 경고 {line.lineId} (센서 {channel})", message=email)
    sms_count = _dispatch_sms_recipients(repo, line, sms)
    alert = AlertRecord(
        alertId=new_alert_id(),
        eventId=f"tension-{line.lineId}-{tension.get('observedAt')}",
        lineId=line.lineId,
        riskLevel="DANGER",
        message=email,
        channel="TENSION_EMAIL+SMS",
        sentAt=utcnow_iso(),
        traceId=trace_id,
        messageId=message_id,
        smsRecipientCount=sms_count,
    )
    repo.put_alert(alert)
    return alert
