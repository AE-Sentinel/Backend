"""Tension load-cell ingestion Lambda (app-ingest-tension).

Triggered by the AWS IoT Rule on ``aesentinel/+/tension``. See
``services.tension_ingest`` for the frame contract and ordering rules.
"""
from __future__ import annotations

import logging

from common.errors import VALIDATION_ERROR
from repositories.app_repository import get_repository
from services import tension_ingest

logging.getLogger().setLevel(logging.INFO)
log = logging.getLogger(__name__)


def handler(event, context=None):
    try:
        result = tension_ingest.ingest(get_repository(), event)
        log.info("tension frame: %s", result)
        return result
    except (TypeError, ValueError, KeyError) as exc:
        log.warning("tension frame rejected: %s", exc)
        return {"status": "REJECTED", "error": {"code": VALIDATION_ERROR, "message": str(exc)}}
