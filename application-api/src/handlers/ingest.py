"""Ingestion Lambda entry point (app-ingest-iot-event).

Triggered by the AWS IoT Rule (same-account invoke) with an
ae.feature.detected event. Validates the event and then runs the inference
orchestration in-process.

For the PoC the orchestrator is invoked in-process for simplicity. In the
documented topology it can instead be a separate Lambda invoked with
RequestResponse; ``services.inference_service.run`` is the shared logic either
way.
"""
from __future__ import annotations

import logging

from common.errors import AppError
from repositories.app_repository import get_repository
from services import inference_service, validation_service

logging.getLogger().setLevel(logging.INFO)
log = logging.getLogger(__name__)


def handler(event, context=None):
    """Lambda handler. ``event`` is the ae.feature.detected envelope."""
    repo = get_repository()
    try:
        validated = validation_service.validate_feature_event(event, repo)
        result = inference_service.run(repo, validated)
        log.info("ingested event %s -> %s", result["eventId"], result["riskLevel"])
        return {"status": "OK", "result": result}
    except AppError as exc:
        # DUPLICATE_EVENT is an expected, non-fatal outcome for at-least-once
        # delivery; other validation failures are client/data errors.
        log.warning("ingest rejected [%s]: %s", exc.code, exc.message)
        return {"status": "REJECTED", "error": exc.to_dict()}
