"""Piezo ingestion Lambda entry point (app-ingest-piezo).

Triggered by the AWS IoT Rule on the piezo topic (``aesentinel/+/piezo``). The
field sensor is a piezoelectric transducer that reports only the mooring line's
structural vibration frequency; this handler converts that reading into the
ae.feature.detected v2 contract (``services.piezo_adapter``) and then runs the
SAME validation + inference pipeline as the AE ingest path. As a result the
SageMaker model, SNS alerting, WebSocket push and dashboard all work unchanged
with frequency-only hardware.
"""
from __future__ import annotations

import logging

from common.errors import AppError, VALIDATION_ERROR
from repositories.app_repository import get_repository
from services import inference_service, piezo_adapter, validation_service

logging.getLogger().setLevel(logging.INFO)
log = logging.getLogger(__name__)


def handler(event, context=None):
    """Lambda handler. ``event`` is a piezo frequency reading (see piezo_adapter)."""
    repo = get_repository()
    try:
        feature_event = piezo_adapter.to_feature_event(event)
        validated = validation_service.validate_feature_event(feature_event, repo)
        result = inference_service.run(repo, validated)
        log.info(
            "piezo ingested %s (%.1f Hz, load %.2f) -> %s",
            result["eventId"],
            feature_event["payload"]["context"]["structuralFreqHz"],
            feature_event["payload"]["context"]["loadRatio"],
            result["riskLevel"],
        )
        return {"status": "OK", "result": result}
    except AppError as exc:
        log.warning("piezo rejected [%s]: %s", exc.code, exc.message)
        return {"status": "REJECTED", "error": exc.to_dict()}
    except (ValueError, KeyError) as exc:
        log.warning("piezo bad reading: %s", exc)
        return {"status": "REJECTED", "error": {"code": VALIDATION_ERROR, "message": str(exc)}}
