"""Cognito Pre sign-up trigger: self sign-up is limited to an email allowlist.

The allowlist lives in SSM Parameter Store (comma-separated emails) so personal
addresses stay out of git and can change without a redeploy. A missing or
empty parameter rejects every self sign-up.
"""
from __future__ import annotations

import os

REJECT_MESSAGE = "NOT_ALLOWLISTED"


def parse_allowlist(value: str) -> set[str]:
    return {e.strip().lower() for e in value.split(",") if e.strip()}


def allowed_emails() -> set[str]:
    import boto3

    ssm = boto3.client("ssm")
    try:
        value = ssm.get_parameter(Name=os.environ["SIGNUP_ALLOWLIST_PARAM"])["Parameter"]["Value"]
    except ssm.exceptions.ParameterNotFound:
        return set()
    return parse_allowlist(value)


def handler(event, context=None):
    # Users an administrator creates are already vetted.
    if event.get("triggerSource") == "PreSignUp_AdminCreateUser":
        return event
    email = (event.get("request", {}).get("userAttributes", {}).get("email") or "").strip().lower()
    if not email or email not in allowed_emails():
        raise Exception(REJECT_MESSAGE)
    return event
