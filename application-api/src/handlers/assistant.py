"""AI assistant Lambda (async-invoked by POST /v1/assistant/messages).

Streams one Claude answer back to the caller's WebSocket connection and writes
the audit record. See services/assistant_service.py.
"""
from __future__ import annotations

import logging

from services import assistant_service

logging.getLogger().setLevel(logging.INFO)


def handler(event, context=None):
    return assistant_service.run(event)
