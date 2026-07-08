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
from services import alert_service, realtime, snapback_service

log = logging.getLogger(__name__)

_WS_TYPE_BY_RISK = {
    records.NORMAL: contracts.WS_LINE_STATUS_UPDATED,
    records.CAUTION: contracts.WS_RISK_CAUTION,
    records.DANGER: contracts.WS_RISK_DANGER,
}


def run(repo, evt: ValidatedFeatureEvent) -> dict:
    """Execute the full inference -> store -> notify pipeline for one event."""
    request = contracts.build_inference_request(evt, new_request_id())
    prediction = contracts.InferenceResponse.from_dict(sagemaker_client.invoke(request))

    line = repo.ensure_line(evt.lineId, evt.siteId, evt.berthId)

    zone = None
    if prediction.riskLevel == records.DANGER:
        zone = snapback_service.compute_zone(
            line,
            tension_kn=evt.context.get("tensionEstimateKn", 0.0),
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
