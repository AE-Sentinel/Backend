"""ID and timestamp helpers.

Interface principles (see docs/contracts/aws-system-repository-and-interface-contract.md):
- Time is a UTC ISO 8601 string with milliseconds, e.g. 2026-07-07T07:00:00.000Z
- eventId is the idempotency/dedup key, traceId is the storage trace key.
"""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4


def utcnow_iso() -> str:
    """Current UTC time as ISO 8601 with milliseconds and a trailing Z."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def new_id(prefix: str) -> str:
    """Generate a prefixed id, e.g. ``req-20260707-a1b2c3d4``."""
    return f"{prefix}-{_stamp()}-{uuid4().hex[:8]}"


def new_event_id() -> str:
    return new_id("evt")


def new_trace_id() -> str:
    return new_id("trc")


def new_request_id() -> str:
    return new_id("req")


def new_alert_id() -> str:
    return new_id("alr")
