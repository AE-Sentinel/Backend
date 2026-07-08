"""Amazon SNS client for worker evacuation alerts (mock fallback locally)."""
from __future__ import annotations

import logging

from common import config
from common.ids import new_id

log = logging.getLogger(__name__)


def publish(subject: str, message: str) -> str:
    """Publish an alert to the SNS topic. Returns a messageId.

    Falls back to logging when no topic is configured (local / PoC).
    """
    if config.use_sns():
        import boto3

        sns = boto3.client("sns", region_name=config.AWS_REGION)
        resp = sns.publish(
            TopicArn=config.SNS_TOPIC_ARN,
            Subject=subject[:100],  # SNS subject limit
            Message=message,
        )
        return resp["MessageId"]

    message_id = new_id("mock-sns")
    log.info("[MOCK SNS] subject=%s message=%s -> %s", subject, message, message_id)
    return message_id
