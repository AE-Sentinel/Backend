"""Inference orchestration (the Orchestrator Lambda's core responsibility).

Given a ValidatedFeatureEvent it:
  1. builds the inference-request.v1 and calls SageMaker,
  2. computes the snap-back zone when the result is DANGER,
  3. stores the event and updates the line's latest status,
  4. broadcasts a ws-risk-message.v1 to the dashboard,
  5. dispatches an SNS evacuation alert when DANGER.
"""
from __future__ import annotations

import logging

from clients import sagemaker_client
from common.ids import new_request_id, utcnow_iso
from models import contracts, records
from models.contracts import ValidatedFeatureEvent
from models.records import EventRecord
from services import alert_service, realtime, snapback_service, window_features

log = logging.getLogger(__name__)

_WS_TYPE_BY_RISK = {
    records.NORMAL: contracts.WS_LINE_STATUS_UPDATED,
    records.CAUTION: contracts.WS_RISK_CAUTION,
    records.DANGER: contracts.WS_RISK_DANGER,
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
    repo.put_event(event)

    # Update the line's latest status snapshot.
    line.riskLevel = prediction.riskLevel
    line.riskScore = prediction.riskScore
    line.updatedAt = now
    line.lastEventId = evt.eventId
    line.snapbackZone = zone
    line.deviceOnline = True
    repo.upsert_line_status(line)

    # Broadcast the risk update to the dashboard.
    ws_data = {
        "lineId": evt.lineId,
        "riskLevel": prediction.riskLevel,
        "riskScore": prediction.riskScore,
    }
    if zone is not None:
        ws_data["snapbackZone"] = zone.to_dict()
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
    if prediction.riskLevel == records.DANGER:
        alert = alert_service.dispatch(repo, event, line)

    return {
        "eventId": evt.eventId,
        "traceId": evt.traceId,
        "lineId": evt.lineId,
        "riskLevel": prediction.riskLevel,
        "riskScore": prediction.riskScore,
        "modelVersion": prediction.modelVersion,
        "snapbackZone": zone.to_dict() if zone else None,
        "alertSent": alert is not None,
    }
