from __future__ import annotations

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-2")
os.environ.setdefault("SIGNUP_ALLOWLIST_PARAM", "/test/allowlist")

from handlers import presignup  # noqa: E402


def _event(email: str, source: str = "PreSignUp_SignUp") -> dict:
    return {"triggerSource": source, "request": {"userAttributes": {"email": email}}, "response": {}}


class PreSignUpTest(unittest.TestCase):
    def test_allowlisted_email_passes_case_insensitive(self) -> None:
        with patch.object(presignup, "allowed_emails", return_value={"a@x.com"}):
            event = _event(" A@X.com ")
            self.assertIs(presignup.handler(event), event)

    def test_unlisted_email_is_rejected(self) -> None:
        with patch.object(presignup, "allowed_emails", return_value={"a@x.com"}):
            with self.assertRaisesRegex(Exception, presignup.REJECT_MESSAGE):
                presignup.handler(_event("b@x.com"))

    def test_empty_allowlist_rejects_everyone(self) -> None:
        with patch.object(presignup, "allowed_emails", return_value=set()):
            with self.assertRaises(Exception):
                presignup.handler(_event("a@x.com"))

    def test_external_provider_is_checked_too(self) -> None:
        with patch.object(presignup, "allowed_emails", return_value=set()):
            with self.assertRaises(Exception):
                presignup.handler(_event("a@x.com", "PreSignUp_ExternalProvider"))

    def test_admin_created_user_skips_allowlist(self) -> None:
        with patch.object(presignup, "allowed_emails", side_effect=AssertionError("not called")):
            event = _event("b@x.com", "PreSignUp_AdminCreateUser")
            self.assertIs(presignup.handler(event), event)

    def test_allowlist_parsing(self) -> None:
        self.assertEqual(presignup.parse_allowlist("A@x.com, b@y.com,,"), {"a@x.com", "b@y.com"})


if __name__ == "__main__":
    unittest.main()
