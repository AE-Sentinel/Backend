"""Inference orchestration (the Orchestrator Lambda's core responsibility).

Given a ValidatedFeatureEvent it:
  1. builds the inference-request.v1 and calls SageMaker,
  2. computes the snap-back zone when the result is DANGER,
  3. requests RAG guidance for CAUTION/DANGER,
  4. stores the event and updates the line's latest status,
  5. broadcasts a ws-risk-message.v1 to the dashboard,
  6. dispatches SNS email and opted-in SMS notifications.
"""
from __future__ import annotations

import logging
import math

from clients import sagemaker_client
from common import config
from common.ids import new_request_id, utcnow_iso
from models import contracts, records
from models.contracts import ValidatedFeatureEvent
from models.records import EventRecord
from services import (
    alert_service,
    guidance_service,
    piezo_adapter,
    realtime,
    snapback_service,
    window_features,
)

log = logging.getLogger(__name__)

_WS_TYPE_BY_RISK = {
    records.NORMAL: contracts.WS_LINE_STATUS_UPDATED,
    records.CAUTION: contracts.WS_RISK_CAUTION,
    records.DANGER: contracts.WS_RISK_DANGER,
}

# Piezo severity comes straight from the measured frequency band so integer
# device readings map deterministically (defaults: <3 Hz NORMAL, 3–5 Hz
# CAUTION, ≥6 Hz DANGER). Operators may retune the cuts at runtime via the
# settings API (piezo_adapter.band_settings).
PIEZO_POLICY_VERSION = "piezo-frequency-policy-v3"


def _piezo_band_probabilities(freq_hz: float, bands: dict) -> dict:
    """Physics-grounded soft class probabilities from band proximity.

    The deterministic cuts stay authoritative for the level, but a logistic
    transition (width 0.35 Hz) around each operator cut expresses how close
    the measurement is to a boundary — 3.0 Hz reads ≈50/50 NORMAL/CAUTION
    instead of a meaningless flat 100%/0%/0%.
    """
    width = 0.35

    def _above(cut: float) -> float:
        x = max(-60.0, min(60.0, (freq_hz - cut) / width))
        return 1.0 / (1.0 + math.exp(-x))

    above_normal = _above(bands["normalMaxHz"])
    above_caution = _above(bands["cautionMaxHz"])
    return {
        records.NORMAL: 1.0 - above_normal,
        records.CAUTION: max(0.0, above_normal - above_caution),
        records.DANGER: above_caution,
    }


def _ema(values: list[float], alpha: float) -> float:
    if not values:
        return 0.0
    acc = values[0]
    for value in values[1:]:
        acc = alpha * value + (1.0 - alpha) * acc
    return acc


def _align_class_probabilities(level: str, probs: dict) -> dict:
    values = {
        records.NORMAL: float(probs.get(records.NORMAL, 0.0)),
        records.CAUTION: float(probs.get(records.CAUTION, 0.0)),
        records.DANGER: float(probs.get(records.DANGER, 0.0)),
    }
    top = max(values.values()) if values else 0.0
    if values.get(level, 0.0) >= top:
        return {k: round(v, 3) for k, v in values.items()}
    values[level] = top + 1e-3
    total = sum(values.values()) or 1.0
    return {k: round(v / total, 3) for k, v in values.items()}


def _apply_piezo_frequency_policy(
    evt: ValidatedFeatureEvent,
    prediction: contracts.InferenceResponse,
    repo=None,
) -> contracts.InferenceResponse:
    """Make the physical piezo frequency band authoritative.

    The field device measures only structural frequency; all AE features sent
    to the model are derived from that same value. A model/window artefact must
    therefore never turn a low-frequency normal reading into CAUTION. The ML
    result remains useful during development, while the final operational
    severity follows the documented frequency bands used by the frontend.
    """
    if evt.context.get("sensorKind") != "piezo":
        return prediction
    freq_hz = evt.context.get("structuralFreqHz")
    if not isinstance(freq_hz, (int, float)) or isinstance(freq_hz, bool):
        return prediction
    ratio = evt.context.get("loadRatio")
    if not isinstance(ratio, (int, float)) or isinstance(ratio, bool):
        ratio = 0.0
    ratio = max(0.0, min(1.0, float(ratio)))
    bands = piezo_adapter.band_settings(repo)
    if float(freq_hz) >= bands["cautionMaxHz"]:
        level = records.DANGER
    elif float(freq_hz) >= bands["normalMaxHz"]:
        level = records.CAUTION
    else:
        level = records.NORMAL
    prediction.riskLevel = level
    prediction.riskScore = round(ratio, 3)
    prediction.classProbabilities = _align_class_probabilities(
        level, _piezo_band_probabilities(float(freq_hz), bands)
    )
    if PIEZO_POLICY_VERSION not in prediction.modelVersion:
        prediction.modelVersion = f"{prediction.modelVersion}+{PIEZO_POLICY_VERSION}"
    return prediction


def _apply_temporal_policy(repo, line_id: str, prediction: contracts.InferenceResponse) -> contracts.InferenceResponse:
    policy = sagemaker_client.current_policy()
    trend = policy.get("trend") or {}
    window_size = max(int(trend.get("windowSize", 5)), 1)
    recent = repo.list_events(line_id=line_id, limit=max(window_size - 1, 0))
    recent_scores = [float(event.riskScore) for event in recent]
    scores = [float(prediction.riskScore), *recent_scores]

    warn = float(policy.get("warnThreshold", 0.35))
    danger = float(policy.get("dangerThreshold", 0.70))
    warn_release = float(policy.get("warnRelease", max(0.0, warn - 0.1)))
    danger_release = float(policy.get("dangerRelease", max(warn, danger - 0.15)))
    high_conf_danger = float(policy.get("highConfidenceDanger", max(0.85, danger + 0.1)))
    alpha = float(trend.get("emaAlpha", 0.5))
    caution_hits = int(trend.get("cautionMinWarnHits", 2))
    danger_hits = int(trend.get("dangerMinDangerHits", 3))

    over_warn = sum(1 for score in scores if score >= warn)
    over_danger = sum(1 for score in scores if score >= danger)
    ema_score = _ema(scores, alpha)
    has_history = bool(recent_scores)
    danger_confirmed = (
        over_danger >= danger_hits
        or (has_history and over_danger >= 2 and ema_score >= danger)
    )

    base_level = prediction.riskLevel
    final_level = records.NORMAL
    if prediction.riskScore >= high_conf_danger:
        final_level = records.DANGER
    elif prediction.riskScore >= danger:
        final_level = records.DANGER if danger_confirmed else records.CAUTION
    elif prediction.riskScore >= warn:
        final_level = records.CAUTION
    elif over_warn >= caution_hits or ema_score >= warn:
        final_level = records.CAUTION
    elif base_level == records.CAUTION and prediction.riskScore >= warn_release:
        final_level = records.CAUTION
    elif base_level == records.DANGER and prediction.riskScore >= danger_release:
        final_level = records.CAUTION

    if final_level == records.NORMAL and base_level == records.CAUTION:
        final_level = records.CAUTION

    prediction.riskLevel = final_level
    prediction.classProbabilities = _align_class_probabilities(final_level, prediction.classProbabilities)
    return prediction


# Fallback rope MBL when neither an explicit tension nor a rope spec rides on
# the event. Replace once Bollard/Line carries the moored line's rope MBL.
NOMINAL_MBL_KN = 600.0


def _tension_estimate(context: dict, risk_score: float) -> float:
    """Estimate line tension (kN) for the snap-back energy proxy.

    Priority: explicit ``tensionEstimateKn`` (e.g. a load cell) → rope MBL ×
    risk-mapped fraction (DANGER ≈ ≥70% MBL) → nominal MBL fallback.
    """
    explicit = context.get("tensionEstimateKn")
    if explicit is not None:
        return max(0.0, float(explicit))
    mbl = float(context.get("ropeMblKn", NOMINAL_MBL_KN) or NOMINAL_MBL_KN)
    fraction = 0.5 + 0.4 * max(0.0, min(1.0, float(risk_score)))
    return fraction * mbl


def _warming_up_prediction() -> contracts.InferenceResponse:
    """No verdict yet — the line has too few events to form a window."""
    return contracts.InferenceResponse(
        riskLevel=records.NORMAL,
        riskScore=0.0,
        classProbabilities={records.NORMAL: 1.0, records.CAUTION: 0.0, records.DANGER: 0.0},
        modelVersion="warming-up",
        inferenceMs=0.0,
    )


def _enrich_guidance_with_kb(repo, event: EventRecord, evt: ValidatedFeatureEvent, line) -> None:
    """Upgrade the instant fallback guidance to the KB-grounded version.

    Runs AFTER the fast status push (the dashboard already turned red) but
    BEFORE alert dispatch, so the email/SMS body carries real KB citations
    instead of the fallback template. Bedrock latency therefore delays only
    the report-grade alert, never the danger signal itself.
    """
    if not config.use_response_guidance():
        return
    guidance = guidance_service.generate(event, line)
    if not isinstance(guidance, dict) or guidance == event.responseGuidance:
        return
    event.responseGuidance = guidance
    headline = (guidance.get("guidance") or {}).get("headline")
    if headline:
        event.alertMessage = str(headline)
    repo.put_event(event)

    if evt.context.get("sensorKind") == "piezo":
        current = repo.get_line(evt.lineId)
        status_current = bool(current and current.statusMeasurementAt == evt.occurredAt)
    else:
        status_current = True
    now = utcnow_iso()
    realtime.push(
        repo,
        contracts.build_ws_message(
            _WS_TYPE_BY_RISK.get(event.riskLevel, contracts.WS_LINE_STATUS_UPDATED),
            evt.traceId,
            {
                "lineId": evt.lineId,
                "riskLevel": event.riskLevel,
                "riskScore": event.riskScore,
                "lastEventId": evt.eventId,
                "occurredAt": evt.occurredAt,
                "statusCurrent": status_current,
                "alertMessage": event.alertMessage,
                "responseGuidance": event.responseGuidance,
                "snapbackZone": event.snapbackZone.to_dict() if event.snapbackZone else None,
            },
            now,
        ),
    )


def run(repo, evt: ValidatedFeatureEvent) -> dict:
    """Execute the full inference -> store -> notify pipeline for one event.

    The model scores the recent event *window* on the line, so we assemble the
    last-W events (window_features) into the request. A line with fewer than
    ``MIN_EVENTS`` events is 'warming up' and reports NORMAL without a model call.
    """
    model_input = window_features.assemble(repo, evt)
    if model_input is None:
        prediction = _warming_up_prediction()
    else:
        request = contracts.build_inference_request(evt, new_request_id(), model_input)
        prediction = contracts.InferenceResponse.from_dict(sagemaker_client.invoke(request))
    prediction = _apply_temporal_policy(repo, evt.lineId, prediction)
    prediction = _apply_piezo_frequency_policy(evt, prediction, repo)

    line = repo.ensure_line(evt.lineId, evt.siteId, evt.berthId)

    zone = None
    if prediction.riskLevel == records.DANGER:
        zone = snapback_service.compute_zone(
            line,
            tension_kn=_tension_estimate(evt.context, prediction.riskScore),
            risk_score=prediction.riskScore,
        )

    now = utcnow_iso()
    event = EventRecord(
        eventId=evt.eventId,
        traceId=evt.traceId,
        lineId=evt.lineId,
        siteId=evt.siteId,
        berthId=evt.berthId,
        riskLevel=prediction.riskLevel,
        riskScore=prediction.riskScore,
        classProbabilities=prediction.classProbabilities,
        modelVersion=prediction.modelVersion,
        occurredAt=evt.occurredAt,
        createdAt=now,
        features=evt.features,
        context=evt.context,
        snapbackZone=zone,
    )

    # The Backend owns orchestration. Response Guidance receives the already-confirmed
    # risk and only returns KB-grounded manager guidance; it never reclassifies
    # the event or dispatches notifications itself.
    #
    # Latency: the danger signal must never wait for Bedrock. The FIRST push
    # ships with the instant local fallback guidance; the KB-grounded version
    # is generated right after that push (_enrich_guidance_with_kb) so the
    # email/SMS alert carries real citations, then follows as a second
    # realtime message upgrading the dashboard card.
    if prediction.riskLevel in (records.CAUTION, records.DANGER):
        event.responseGuidance = guidance_service.fallback(event, line)
        event.alertMessage = event.responseGuidance["guidance"]["headline"]
    repo.put_event(event)

    # Update the latest snapshot monotonically by measurement time: a slow
    # older invocation must never roll back a newer result, but a result that
    # merely lags newer raw readings (continuous streams: readings every 1-2s,
    # inference 1.5s+, DANGER guidance seconds more) must still advance the
    # status — otherwise the dashboard state freezes while Hz keeps updating.
    is_piezo = evt.context.get("sensorKind") == "piezo"
    if is_piezo:
        status_current = repo.apply_line_inference_if_current(
            evt.lineId,
            evt.occurredAt,
            risk_level=prediction.riskLevel,
            risk_score=prediction.riskScore,
            event_id=evt.eventId,
            snapback_zone=zone,
            updated_at=now,
        )
        line = repo.get_line(evt.lineId) or line
    else:
        line.riskLevel = prediction.riskLevel
        line.riskScore = prediction.riskScore
        line.updatedAt = now
        line.lastEventId = evt.eventId
        line.snapbackZone = zone
        line.deviceOnline = True
        line.lastSeenAt = now
        repo.upsert_line_status(line)
        status_current = True

    # Broadcast the risk update to the dashboard.
    ws_data = {
        "lineId": evt.lineId,
        "riskLevel": prediction.riskLevel,
        "riskScore": prediction.riskScore,
        # ``lastEventId`` lets a connected dashboard move its detail view to
        # the newly persisted event without waiting for the next REST refresh.
        "lastEventId": evt.eventId,
        "occurredAt": evt.occurredAt,
        # false means the event is valid/history-worthy, but a newer sensor
        # measurement already owns the line's current status snapshot.
        "statusCurrent": status_current,
        "deviceOnline": True,
        "lastSeenAt": line.lastSeenAt or now,
        # Explicit null clears a previous DANGER zone when the line recovers.
        "snapbackZone": zone.to_dict() if zone is not None else None,
    }
    if event.responseGuidance is not None:
        ws_data["alertMessage"] = event.alertMessage
        ws_data["responseGuidance"] = event.responseGuidance
    # Frequency-only piezo devices are the field source used by AE-Sentinel.
    # Carry the small raw-reading projection on the realtime message so the UI
    # can render the measurement immediately; the full durable event remains
    # available from GET /v1/events/{eventId}.
    sensor_kind = evt.context.get("sensorKind")
    freq_hz = evt.context.get("structuralFreqHz")
    if sensor_kind == "piezo" and isinstance(freq_hz, (int, float)):
        measurement = {
            "sensorKind": "PIEZO",
            "eventId": evt.eventId,
            "freqHz": float(freq_hz),
        }
        if line.sensorId:
            measurement["sensorId"] = line.sensorId
        load_ratio = evt.context.get("loadRatio")
        if isinstance(load_ratio, (int, float)):
            measurement["loadRatio"] = float(load_ratio)
        ws_data["measurement"] = measurement
    realtime.push(
        repo,
        contracts.build_ws_message(
            _WS_TYPE_BY_RISK.get(prediction.riskLevel, contracts.WS_LINE_STATUS_UPDATED),
            evt.traceId,
            ws_data,
            now,
        ),
    )

    alert = None
    if prediction.riskLevel in (records.CAUTION, records.DANGER):
        _enrich_guidance_with_kb(repo, event, evt, line)
        alert = alert_service.dispatch(repo, event, line)

    return {
        "eventId": evt.eventId,
        "traceId": evt.traceId,
        "lineId": evt.lineId,
        "riskLevel": prediction.riskLevel,
        "riskScore": prediction.riskScore,
        "modelVersion": prediction.modelVersion,
        "snapbackZone": zone.to_dict() if zone else None,
        "responseGuidance": event.responseGuidance,
        "alertSent": alert is not None,
    }
