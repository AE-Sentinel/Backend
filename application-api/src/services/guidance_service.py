"""Backend -> Response Guidance Lambda orchestration and safety fallback."""
from __future__ import annotations

import logging

from clients import guidance_client
from common import config
from common.ids import new_request_id, utcnow_iso
from models import records
from models.records import EventRecord, LineStatus

log = logging.getLogger(__name__)

GUIDANCE_SCHEMA_VERSION = "1.0.0"
GUIDANCE_TYPE = "response.guidance.generated"
CONFIDENCE_LEVELS = {"HIGH", "MEDIUM", "LOW"}


def build_request(event: EventRecord, line: LineStatus) -> dict:
    """Build canonical ``agent-request.v1`` from the persisted event shape."""
    return {
        "schemaVersion": GUIDANCE_SCHEMA_VERSION,
        "requestId": new_request_id(),
        "traceId": event.traceId,
        "eventId": event.eventId,
        "lineId": event.lineId,
        "siteId": event.siteId,
        "berthId": event.berthId,
        "bollardId": line.bollardId,
        "vesselId": line.vesselId,
        "riskLevel": event.riskLevel,
        "riskScore": event.riskScore,
        "classProbabilities": event.classProbabilities,
        "modelVersion": event.modelVersion,
        "features": event.features,
        "context": event.context,
    }


def _fallback_guidance(event: EventRecord) -> dict:
    templates = {
        records.CAUTION: {
            "headline": f"{event.lineId} 주의. 현장 점검과 감시를 강화하십시오",
            "situation": "계류삭에서 이상 징후가 감지되었습니다. 현장 규정에 따라 예방 조치가 필요합니다.",
            "immediateActions": ["계류삭 상태 육안 점검", "위험구역 감시 주기 단축"],
            "followupActions": ["장력 재분배 검토", "외력 요인 확인", "조치 내용 기록·보고"],
        },
        records.DANGER: {
            "headline": f"{event.lineId} 위험. 데드존 통제·작업 중단·인원 이탈 확인",
            "situation": "계류삭 파단과 스냅백 위험이 감지되었습니다. 인명 보호를 최우선으로 조치하십시오.",
            "immediateActions": [
                "스냅백 위험구역 내 인원 이탈 완료 확인",
                "해당 선석 작업 즉시 중단",
                "위험구역 접근 통제",
            ],
            "followupActions": [
                "선박 측에 계류 재조정 요청",
                "인접 라인 연쇄 파단 가능성 점검",
                "비상 보고 체계 가동",
            ],
        },
    }
    selected = templates.get(event.riskLevel, {
        "headline": f"{event.lineId} 정상",
        "situation": "계류삭이 정상 범위입니다.",
        "immediateActions": [],
        "followupActions": ["정기 순찰과 상태 기록 유지"],
    })
    return {
        "riskLevel": event.riskLevel,
        **selected,
        "citations": ["fallback-template (RAG 미응답)"],
        "confidence": "LOW",
    }


def _string_list(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _normalize_response(raw: dict, event: EventRecord) -> dict:
    if raw.get("schemaVersion") != GUIDANCE_SCHEMA_VERSION:
        raise ValueError("unsupported response guidance schemaVersion")
    if raw.get("type") != GUIDANCE_TYPE:
        raise ValueError("invalid response guidance type")
    if raw.get("traceId") != event.traceId or raw.get("eventId") != event.eventId:
        raise ValueError("response guidance correlation mismatch")
    if raw.get("riskLevel") != event.riskLevel:
        raise ValueError("guidance generation attempted to change the confirmed riskLevel")

    source = raw.get("source")
    if source != "KB":
        source = "KB"
    guidance = raw.get("guidance")
    if not isinstance(guidance, dict):
        raise ValueError("response guidance is missing guidance")
    headline = str(guidance.get("headline") or "").strip()
    if not headline:
        raise ValueError("response guidance headline is empty")

    normalized_guidance = {
        "riskLevel": event.riskLevel,
        "headline": headline[:90],
        "situation": str(guidance.get("situation") or "").strip(),
        "immediateActions": _string_list(guidance.get("immediateActions")),
        "followupActions": _string_list(guidance.get("followupActions")),
        "citations": _string_list(guidance.get("citations")),
        "confidence": guidance.get("confidence")
        if guidance.get("confidence") in CONFIDENCE_LEVELS
        else "LOW",
    }
    return {
        "schemaVersion": GUIDANCE_SCHEMA_VERSION,
        "type": GUIDANCE_TYPE,
        "traceId": event.traceId,
        "eventId": event.eventId,
        "generatedAt": raw.get("generatedAt") or utcnow_iso(),
        "lineId": event.lineId,
        "vesselId": raw.get("vesselId"),
        "siteId": event.siteId,
        "riskLevel": event.riskLevel,
        "riskScore": event.riskScore,
        "source": source,
        # Dispatch is always a Backend responsibility in the canonical flow.
        "alertDispatched": False,
        "guidance": normalized_guidance,
    }


def _fallback_response(event: EventRecord, line: LineStatus) -> dict:
    return {
        "schemaVersion": GUIDANCE_SCHEMA_VERSION,
        "type": GUIDANCE_TYPE,
        "traceId": event.traceId,
        "eventId": event.eventId,
        "generatedAt": utcnow_iso(),
        "lineId": event.lineId,
        "vesselId": line.vesselId,
        "siteId": event.siteId,
        "riskLevel": event.riskLevel,
        "riskScore": event.riskScore,
        "source": "KB",
        "alertDispatched": False,
        "guidance": _fallback_guidance(event),
    }


def fallback(event: EventRecord, line: LineStatus) -> dict:
    """Instant local guidance (no Bedrock call) for latency-critical dispatch."""
    return _fallback_response(event, line)


def generate(event: EventRecord, line: LineStatus) -> dict:
    """Return valid response guidance, including on RAG failure."""
    if not config.use_response_guidance():
        log.info("guidance Lambda is not configured; using fallback for %s", event.eventId)
        return _fallback_response(event, line)
    try:
        return _normalize_response(guidance_client.invoke(build_request(event, line)), event)
    except Exception:  # noqa: BLE001 - safety path must always return guidance
        log.exception("guidance generation failed for event %s; using fallback", event.eventId)
        return _fallback_response(event, line)
