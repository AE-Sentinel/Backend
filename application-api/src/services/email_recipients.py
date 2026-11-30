"""Alert email recipients = email subscriptions of the SNS alerts topic.

alert_service publishes every CAUTION/DANGER email to the topic, so the topic's
email subscriptions are the recipient list. SNS mails a confirmation link; a
subscription stays PENDING (no id, cannot be removed) until the person confirms.
"""
from __future__ import annotations

import re

from common import config
from common.errors import ALREADY_EXISTS, AppError, VALIDATION_ERROR

EMAIL = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
SUBSCRIPTION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EMAIL_RECIPIENT_NOT_FOUND = "EMAIL_RECIPIENT_NOT_FOUND"


def _topic() -> str:
    if not config.SNS_TOPIC_ARN:
        raise AppError("EMAIL_NOT_CONFIGURED", "경보 SNS 토픽이 설정되지 않았습니다.", 503)
    return config.SNS_TOPIC_ARN


def _client():
    import boto3

    return boto3.client("sns", region_name=config.AWS_REGION)


def list_recipients(sns=None) -> list[dict]:
    topic, sns = _topic(), sns or _client()
    items, token = [], None
    while True:
        resp = sns.list_subscriptions_by_topic(TopicArn=topic, **({"NextToken": token} if token else {}))
        for sub in resp.get("Subscriptions", []):
            arn = sub.get("SubscriptionArn", "")
            if sub.get("Protocol") != "email" or arn == "Deleted":
                continue
            confirmed = arn.startswith(f"{topic}:")
            items.append({
                "id": arn.rsplit(":", 1)[1] if confirmed else None,
                "email": sub.get("Endpoint", ""),
                "status": "CONFIRMED" if confirmed else "PENDING",
            })
        token = resp.get("NextToken")
        if not token:
            return sorted(items, key=lambda r: r["email"].lower())


def add_recipient(body: dict | None, sns=None) -> dict:
    email = str((body or {}).get("email") or "").strip()
    if len(email) > 254 or not EMAIL.match(email):
        raise AppError(VALIDATION_ERROR, "올바른 이메일 주소를 입력하십시오.", 400)
    sns = sns or _client()
    if any(r["email"].lower() == email.lower() for r in list_recipients(sns)):
        raise AppError(ALREADY_EXISTS, "이미 등록된 이메일입니다. 확인 대기 중이면 받은 메일의 확인 링크를 누르십시오.", 409)
    sns.subscribe(TopicArn=_topic(), Protocol="email", Endpoint=email)
    return {"id": None, "email": email, "status": "PENDING"}


def remove_recipient(subscription_id: str, sns=None) -> dict:
    if not SUBSCRIPTION_ID.match(subscription_id or ""):
        raise AppError(VALIDATION_ERROR, "구독 ID 형식이 올바르지 않습니다.", 400)
    sns = sns or _client()
    if not any(r["id"] == subscription_id for r in list_recipients(sns)):
        raise AppError(EMAIL_RECIPIENT_NOT_FOUND, "등록된 이메일 수신자가 아닙니다.", 404)
    sns.unsubscribe(SubscriptionArn=f"{_topic()}:{subscription_id}")
    return {"deleted": True, "id": subscription_id}
