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

from common.errors import AppError, SENSOR_NOT_BOUND, VALIDATION_ERROR
from repositories.app_repository import get_repository
from services import inference_service, piezo_adapter, sensor_presence, validation_service

logging.getLogger().setLevel(logging.INFO)
log = logging.getLogger(__name__)


def handler(event, context=None):
    """Lambda handler. ``event`` is a piezo frequency reading (see piezo_adapter)."""
    repo = get_repository()
    try:
        sensor_id = piezo_adapter.resolve_sensor_id(event)
        line = repo.get_line_by_sensor_id(sensor_id)
        if line is None:
            raise AppError(
                SENSOR_NOT_BOUND,
                f"sensorId {sensor_id} is not assigned to a mooring line",
                409,
            )
        feature_event = piezo_adapter.to_feature_event(event, line, sensor_id)
        bands = piezo_adapter.band_settings(repo)
        ignored = piezo_adapter.ignore_reason(
            feature_event, line, active_floor=bands["minActiveHz"]
        )
        if ignored == piezo_adapter.BELOW_ACTIVE_FREQUENCY:
            # Idle/slack-band values are still real, current measurements. The
            # dashboard must keep updating in realtime, so publish the raw
            # reading over WebSocket — only ML inference/event creation is
            # skipped for the sub-floor band. An idle rope carries no load, so
            # the shown status also returns to NORMAL (band policy semantics).
            sensor_presence.clear_line_risk_if_idle(repo, line, feature_event)
            published = sensor_presence.publish_piezo_reading(repo, line, feature_event)
            if published is None:
                log.info(
                    "piezo ignored %s (%.2f Hz): OUT_OF_ORDER_READING",
                    feature_event["eventId"],
                    feature_event["payload"]["context"]["structuralFreqHz"],
                )
                return {
                    "status": "IGNORED",
                    "reason": piezo_adapter.OUT_OF_ORDER_READING,
                    "eventId": feature_event["eventId"],
                    "freqHz": feature_event["payload"]["context"]["structuralFreqHz"],
                }
            log.info(
                "piezo telemetry-only %s (%.2f Hz): below active floor, inference skipped",
                feature_event["eventId"],
                feature_event["payload"]["context"]["structuralFreqHz"],
            )
            return {
                "status": "TELEMETRY_ONLY",
                "reason": piezo_adapter.BELOW_ACTIVE_FREQUENCY,
                "eventId": feature_event["eventId"],
                "freqHz": feature_event["payload"]["context"]["structuralFreqHz"],
            }
        if ignored:
            sensor_presence.record_ignored_reading(repo, line)
            log.info(
                "piezo ignored %s (%.2f Hz): %s",
                feature_event["eventId"],
                feature_event["payload"]["context"]["structuralFreqHz"],
                ignored,
            )
            return {
                "status": "IGNORED",
                "reason": ignored,
                "eventId": feature_event["eventId"],
                "freqHz": feature_event["payload"]["context"]["structuralFreqHz"],
            }
        validated = validation_service.validate_feature_event(feature_event, repo)
        # Raw telemetry + presence is pushed immediately. SageMaker can take
        # seconds under cold start, so its risk result is a separate update.
        published = sensor_presence.publish_piezo_reading(repo, line, feature_event)
        if published is None:
            log.info(
                "piezo ignored %s (%.2f Hz): OUT_OF_ORDER_READING",
                feature_event["eventId"],
                feature_event["payload"]["context"]["structuralFreqHz"],
            )
            return {
                "status": "IGNORED",
                "reason": piezo_adapter.OUT_OF_ORDER_READING,
                "eventId": feature_event["eventId"],
                "freqHz": feature_event["payload"]["context"]["structuralFreqHz"],
            }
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
