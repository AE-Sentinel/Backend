"""IoT lifecycle/heartbeat and scheduled offline timeout Lambda."""
from __future__ import annotations

import logging

from common.errors import VALIDATION_ERROR
from repositories.app_repository import get_repository
from services import sensor_presence

logging.getLogger().setLevel(logging.INFO)
log = logging.getLogger(__name__)


def handler(event, context=None):
    repo = get_repository()
    try:
        if not isinstance(event, dict):
            raise ValueError("sensor presence event must be a JSON object")
        if event.get("sensorStatus") == sensor_presence.TIMEOUT_SWEEP:
            result = sensor_presence.sweep_timeouts(repo)
        else:
            result = sensor_presence.update(repo, event)
        log.info("sensor presence result: %s", result)
        return result
    except (TypeError, ValueError, KeyError) as exc:
        log.warning("sensor presence rejected: %s", exc)
        return {
            "status": "REJECTED",
            "error": {"code": VALIDATION_ERROR, "message": str(exc)},
        }
