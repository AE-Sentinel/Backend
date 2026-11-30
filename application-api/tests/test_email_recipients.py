from __future__ import annotations

import unittest
from unittest.mock import patch

from common.errors import AppError
from services import email_recipients as er

TOPIC = "arn:aws:sns:ap-northeast-2:123456789012:ae-sentinel-app-alerts"
SUB = "0f8e6a1c-2b3d-4e5f-8a9b-0c1d2e3f4a5b"


class FakeSns:
    def __init__(self, subs):
        self.subs = subs
        self.subscribed, self.unsubscribed = [], []

    def list_subscriptions_by_topic(self, TopicArn, NextToken=None):
        assert TopicArn == TOPIC
        if NextToken is None:  # two pages
            return {"Subscriptions": self.subs[:1], "NextToken": "p2"}
        return {"Subscriptions": self.subs[1:]}

    def subscribe(self, **kw):
        self.subscribed.append(kw)

    def unsubscribe(self, **kw):
        self.unsubscribed.append(kw)


def sub(email, arn, protocol="email"):
    return {"Endpoint": email, "SubscriptionArn": arn, "Protocol": protocol}


@patch.object(er.config, "SNS_TOPIC_ARN", TOPIC)
class EmailRecipientsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sns = FakeSns([
            sub("b@example.com", "PendingConfirmation"),
            sub("A@example.com", f"{TOPIC}:{SUB}"),
            sub("+821000000000", f"{TOPIC}:x", protocol="sms"),
            sub("gone@example.com", "Deleted"),
        ])

    def test_lists_email_subscriptions_across_pages(self) -> None:
        self.assertEqual(er.list_recipients(self.sns), [
            {"id": SUB, "email": "A@example.com", "status": "CONFIRMED"},
            {"id": None, "email": "b@example.com", "status": "PENDING"},
        ])

    def test_add_subscribes_and_rejects_duplicates_and_bad_input(self) -> None:
        self.assertEqual(er.add_recipient({"email": " new@example.co.kr "}, self.sns)["status"], "PENDING")
        self.assertEqual(self.sns.subscribed, [{"TopicArn": TOPIC, "Protocol": "email", "Endpoint": "new@example.co.kr"}])
        for body in ({"email": "a@example.com"}, {"email": "not-an-email"}, {"email": "a@b"}, {}):
            with self.assertRaises(AppError):
                er.add_recipient(body, self.sns)
        self.assertEqual(len(self.sns.subscribed), 1)

    def test_remove_only_confirmed_subscriptions_of_this_topic(self) -> None:
        self.assertTrue(er.remove_recipient(SUB, self.sns)["deleted"])
        self.assertEqual(self.sns.unsubscribed, [{"SubscriptionArn": f"{TOPIC}:{SUB}"}])
        for bad in ("../x", "0f8e6a1c-2b3d-4e5f-8a9b-000000000000", ""):
            with self.assertRaises(AppError):
                er.remove_recipient(bad, self.sns)
        self.assertEqual(len(self.sns.unsubscribed), 1)

    def test_missing_topic_is_service_unavailable(self) -> None:
        with patch.object(er.config, "SNS_TOPIC_ARN", ""):
            with self.assertRaises(AppError) as ctx:
                er.list_recipients(self.sns)
        self.assertEqual(ctx.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
