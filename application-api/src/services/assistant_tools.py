"""Read-only tools the AI assistant may call. No tool writes or acknowledges anything.

Each handler returns compact JSON (personal fields such as ``handledBy`` are never
included) plus a one-line summary for the audit log.
"""
from __future__ import annotations

import json
import os

from common.errors import AppError
from services import marine_service, query_service

_NULLABLE_STR = {"type": ["string", "null"]}


def _tool(name: str, description: str, properties: dict) -> dict:
    return {
        "name": name,
        "description": description,
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }


TOOLS = [
    _tool(
        "get_lines",
        "계류삭 실시간 상태(위험 단계·위험 점수·센서 연결·소속 선박·볼라드·갱신 시각)를 조회한다. "
        "vessel_id 또는 line_id로 좁힐 수 있고, 둘 다 null이면 전체를 위험 순서로 반환한다.",
        {"vessel_id": _NULLABLE_STR, "line_id": _NULLABLE_STR},
    ),
    _tool(
        "get_danger_zones",
        "현재 위험(DANGER) 단계인 계류삭의 스냅백 위험 반경(m)과 볼라드를 조회한다.",
        {},
    ),
    _tool(
        "get_recent_events",
        "최근 위험 판정 이벤트 목록을 최신순으로 조회한다. risk_level은 CAUTION, DANGER, ABNORMAL(주의+위험) 또는 null.",
        {
            "line_id": _NULLABLE_STR,
            "risk_level": _NULLABLE_STR,
            "limit": {"type": "integer", "description": "1~20"},
        },
    ),
    _tool(
        "get_event",
        "이벤트 1건의 상세(특징량 요약, 위험 반경, 조치 상태, 생성된 대응 가이드)를 조회한다.",
        {"event_id": {"type": "string"}},
    ),
    _tool(
        "get_vessels",
        "선박 목록과 상태(BERTHED 접안, APPROACHING 접근 중, DEPARTED 출항), 선석, 전장을 조회한다.",
        {},
    ),
    _tool(
        "get_marine_conditions",
        "국립해양조사원 부산 조위관측소의 최신 실측(조위·추세, 풍향·풍속, 최대순간풍속, 수온, 기온, 유속)과 다음 고조·저조를 조회한다.",
        {},
    ),
    _tool(
        "search_manual",
        "계류 안전 매뉴얼·지침 지식베이스에서 관련 구절을 검색한다. 대응 절차나 근거가 필요할 때 사용한다.",
        {"query": {"type": "string"}},
    ),
]
# Prompt caching: one breakpoint after the (deterministic) tool list.
TOOLS[-1] = {**TOOLS[-1], "cache_control": {"type": "ephemeral"}}

PROGRESS_LABEL = {
    "get_lines": "계류삭 상태 조회 중",
    "get_danger_zones": "스냅백 위험 반경 조회 중",
    "get_recent_events": "최근 이벤트 조회 중",
    "get_event": "이벤트 상세 조회 중",
    "get_vessels": "선박 현황 조회 중",
    "get_marine_conditions": "부산항 해양 실측 조회 중",
    "search_manual": "매뉴얼 검색 중",
}

_RISK_ORDER = {"DANGER": 2, "CAUTION": 1, "NORMAL": 0}


def _monitoring_active(line: dict) -> bool:
    # same rule as the dashboard (frontend twin/palette.ts isLineMonitoringActive)
    if not line.get("vesselId") or line.get("sensorMode") == "PENDING":
        return False
    return line.get("sensorMode") == "VIRTUAL" or bool(line.get("deviceOnline"))


def _radius(line: dict) -> float:
    zone = line.get("snapbackZone") or {}
    return min(80.0, max(10.0, float(zone.get("radiusMeters") or 30)))  # = frontend snapbackRadius()


def _line_view(line: dict) -> dict:
    active = _monitoring_active(line)
    return {
        "lineId": line["lineId"],
        "vesselId": line.get("vesselId"),
        "bollardId": line.get("bollardId"),
        "berthId": line.get("berthId"),
        "riskLevel": line["riskLevel"] if active else "NORMAL",
        "riskScore": line.get("riskScore"),
        "monitoringActive": active,
        "sensorMode": line.get("sensorMode"),
        "deviceOnline": line.get("deviceOnline"),
        "updatedAt": line.get("updatedAt"),
    }


def _event_view(event: dict, detail: bool = False) -> dict:
    guidance = (event.get("responseGuidance") or {}).get("guidance") or {}
    view = {
        "eventId": event["eventId"],
        "lineId": event.get("lineId"),
        "riskLevel": event.get("riskLevel"),
        "riskScore": event.get("riskScore"),
        "occurredAt": event.get("occurredAt"),
        "workflowStatus": event.get("workflowStatus"),
        "acknowledged": event.get("acknowledged"),
        "guidanceHeadline": guidance.get("headline"),
    }
    if detail:
        zone = event.get("snapbackZone") or {}
        view.update(
            alertMessage=event.get("alertMessage"),
            snapbackRadiusMeters=zone.get("radiusMeters"),
            immediateActions=guidance.get("immediateActions"),
            classProbabilities=event.get("classProbabilities"),
            modelVersion=event.get("modelVersion"),
        )
    return view


def _search_manual(query: str) -> dict:
    kb_id = os.environ.get("KNOWLEDGE_BASE_ID", "")
    if not kb_id:
        return {"error": "매뉴얼 지식베이스가 설정되지 않았습니다."}
    import boto3

    resp = boto3.client("bedrock-agent-runtime").retrieve(
        knowledgeBaseId=kb_id,
        retrievalQuery={"text": query[:1000]},
        retrievalConfiguration={"vectorSearchConfiguration": {"numberOfResults": 4}},
    )
    passages = []
    for r in resp.get("retrievalResults", []) or []:
        loc = r.get("location") or {}
        source = (r.get("metadata") or {}).get("x-amz-bedrock-kb-source-uri") or (loc.get("s3Location") or {}).get("uri")
        text = str((r.get("content") or {}).get("text") or "").strip()
        if text:
            passages.append({"source": source, "text": text[:1500]})
    return {"passages": passages}


def run_tool(name: str, args: dict, repo) -> tuple[str, str, bool]:
    """Execute one tool. Returns (JSON content for Claude, audit summary, is_error)."""
    try:
        if name == "get_lines":
            lines = [_line_view(l) for l in query_service.list_lines(repo)]
            if args.get("vessel_id"):
                lines = [l for l in lines if l["vesselId"] == args["vessel_id"]]
            if args.get("line_id"):
                lines = [l for l in lines if l["lineId"] == args["line_id"]]
            lines.sort(key=lambda l: (-_RISK_ORDER.get(l["riskLevel"], 0), -(l["riskScore"] or 0)))
            out, summary = {"lines": lines}, f"{len(lines)} lines"
        elif name == "get_danger_zones":
            zones = [
                {"lineId": l["lineId"], "bollardId": l.get("bollardId"), "vesselId": l.get("vesselId"),
                 "radiusMeters": _radius(l), "riskScore": l.get("riskScore"), "updatedAt": l.get("updatedAt")}
                for l in query_service.list_lines(repo)
                if _monitoring_active(l) and l["riskLevel"] == "DANGER"
            ]
            out, summary = {"dangerZones": zones}, f"{len(zones)} zones"
        elif name == "get_recent_events":
            events = query_service.list_events(
                repo, args.get("line_id"), args.get("risk_level"), min(20, max(1, int(args.get("limit") or 5)))
            )
            out, summary = {"events": [_event_view(e) for e in events]}, f"{len(events)} events"
        elif name == "get_event":
            out = _event_view(query_service.get_event(repo, args["event_id"]), detail=True)
            summary = f"event {args['event_id']}"
        elif name == "get_vessels":
            vessels = [
                {k: v.get(k) for k in ("vesselId", "name", "vesselType", "status", "berthId", "lengthOverallM", "updatedAt")}
                for v in query_service.list_vessels(repo)
            ]
            out, summary = {"vessels": vessels}, f"{len(vessels)} vessels"
        elif name == "get_marine_conditions":
            out = marine_service.marine_context()
            summary = f"marine observedAt {out.get('observedAt')}"
        elif name == "search_manual":
            out = _search_manual(args["query"])
            summary = f"{len(out.get('passages', []))} passages"
        else:
            return json.dumps({"error": f"unknown tool {name}"}), f"unknown tool {name}", True
    except AppError as exc:
        return json.dumps({"error": exc.message}, ensure_ascii=False), f"error {exc.code}", True
    return json.dumps(out, ensure_ascii=False, default=str), summary, False
