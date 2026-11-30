"""REST API Lambda entry point (API Gateway proxy).

A single router Lambda serving all ``/v1`` routes plus self-hosted API docs.

    Lines    GET/POST         /v1/lines
             GET/PUT/DELETE   /v1/lines/{lineId}
             POST             /v1/lines/{lineId}/sensor  (계류삭별 피에조 센서 연동)
    Events   GET/POST         /v1/events            (GET query: lineId, riskLevel, limit)
             GET/PUT/DELETE   /v1/events/{eventId}
             POST             /v1/events/{eventId}/ack
             POST             /v1/events/{eventId}/workflow
    Dashboard GET             /v1/dashboard/summary
    Assistant POST            /v1/assistant/messages (AI 대응 가이드 질문; 답변은 WebSocket assistant.* 프레임)
    Port     GET              /v1/port/marine       (KHOA 부산 조위·풍속·유속 실측, 5분 캐시)
             GET              /v1/port/calls        (해양수산부 Port-MIS 북항 화물선 재항·입출항, 10분 캐시)
             GET              /v1/port/log          (관제일지: 입출항·위험 판정·경보·선박 상태·도선 기준 변화, query: from, to)
    Alerts   GET              /v1/alerts            (query: limit)
             GET/DELETE       /v1/alerts/{alertId}
             POST             /v1/alerts/test
    SMS      GET/POST          /v1/sms-recipients
    Tension  GET/PUT           /v1/settings/tension-binding   (sensor 1/2 -> lineId)
    Email    GET/POST          /v1/email-recipients   (SNS alert topic email subscriptions)
             DELETE            /v1/email-recipients/{subscriptionId}
             GET/PUT/DELETE    /v1/sms-recipients/{recipientId}
    Settings GET/PUT           /v1/settings/piezo-bands
    Vessels  GET/POST         /v1/vessels
             GET/PUT/DELETE   /v1/vessels/{vesselId}
             POST             /v1/vessels/{vesselId}/berthing   (접안: 라인 자동 귀속)
             POST             /v1/vessels/{vesselId}/departure  (출항: 라인 해제)
    Bollards GET/POST         /v1/bollards          (안벽 연결 지점 자산)
             GET/PUT/DELETE   /v1/bollards/{bollardId}
    Sensors  GET              /v1/sensors           (AWS IoT 피에조 센서 인벤토리)
    Docs     GET              /docs                 (Swagger UI)
             GET              /openapi.yaml         (OpenAPI spec)

Reads come from query_service, writes from command_service.  Domain reads use
the repository; the sensor inventory read is sourced from the AWS IoT registry.
"""
from __future__ import annotations

import logging

from apidocs import view as apidocs_view
from common import rest
from common.errors import AppError, ROUTE_NOT_FOUND
from common.ids import new_request_id
from models import records
from repositories.app_repository import get_repository
from services import assistant_service, command_service, email_recipients, tension_binding, marine_service, port_call_service, port_log_service, query_service, tension_control

log = logging.getLogger(__name__)


def _segments(path: str) -> list[str]:
    """Return path segments after an optional ``/v1`` (or stage) prefix."""
    parts = [p for p in path.split("/") if p]
    if parts and parts[0] == "v1":
        parts = parts[1:]
    return parts


def _events_limit(event: dict) -> int:
    limit = int(rest.query_param(event, "limit", "50") or 50)
    return max(1, min(limit, 200))


def _route(event: dict, repo):
    method = rest.get_method(event)
    if method == "OPTIONS":
        return {}  # CORS preflight

    seg = _segments(rest.get_path(event))

    # --- lines ---
    if seg == ["lines"]:
        if method == "GET":
            return query_service.list_lines(repo)
        if method == "POST":
            return command_service.create_line(repo, rest.parse_body(event))
    if len(seg) == 2 and seg[0] == "lines":
        line_id = seg[1]
        if method == "GET":
            return query_service.get_line(repo, line_id)
        if method == "PUT":
            return command_service.update_line(repo, line_id, rest.parse_body(event))
        if method == "DELETE":
            return command_service.delete_line(repo, line_id)
    # one-time piezo onboarding for an individual mooring line
    if len(seg) == 3 and seg[0] == "lines" and seg[2] == "sensor" and method == "POST":
        return command_service.provision_line_sensor(repo, seg[1], rest.parse_body(event))

    # --- events ---
    if seg == ["events"]:
        if method == "GET":
            return query_service.list_events(
                repo,
                line_id=rest.query_param(event, "lineId"),
                risk_level=rest.query_param(event, "riskLevel"),
                limit=_events_limit(event),
            )
        if method == "POST":
            return command_service.create_event(repo, rest.parse_body(event))
    if len(seg) == 3 and seg[0] == "events" and seg[2] == "ack" and method == "POST":
        return query_service.ack_event(repo, seg[1])
    if len(seg) == 3 and seg[0] == "events" and seg[2] == "workflow" and method == "POST":
        return command_service.update_event_workflow(repo, seg[1], rest.parse_body(event))
    if len(seg) == 2 and seg[0] == "events":
        event_id = seg[1]
        if method == "GET":
            return query_service.get_event(repo, event_id)
        if method == "PUT":
            return command_service.update_event(repo, event_id, rest.parse_body(event))
        if method == "DELETE":
            return command_service.delete_event(repo, event_id)

    # --- dashboard ---
    if seg == ["dashboard", "summary"] and method == "GET":
        return query_service.dashboard_summary(repo)
    if seg == ["port", "marine"] and method == "GET":
        return marine_service.marine_context()
    if seg == ["port", "calls"] and method == "GET":
        return port_call_service.port_calls_view()
    if seg == ["port", "log"] and method == "GET":
        return port_log_service.port_log(repo, rest.query_param(event, "from"), rest.query_param(event, "to"))
    if seg == ["assistant", "messages"] and method == "POST":
        claims = ((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt", {}).get("claims") or {}
        return assistant_service.submit(rest.parse_body(event), claims.get("sub"))

    # --- alerts ---
    if seg == ["alerts", "test"] and method == "POST":
        body = rest.parse_body(event)
        return query_service.send_test_alert(
            repo,
            line_id=body.get("lineId"),
            risk_level=str(body.get("riskLevel") or records.DANGER).upper(),
        )
    if seg == ["alerts"] and method == "GET":
        return query_service.list_alerts(repo, _events_limit(event))
    if len(seg) == 2 and seg[0] == "alerts":
        alert_id = seg[1]
        if method == "GET":
            return query_service.get_alert(repo, alert_id)
        if method == "DELETE":
            return command_service.delete_alert(repo, alert_id)

    # --- operator settings ---
    if seg == ["settings", "tension-thresholds"] and method in ("GET", "PUT"):
        claims = ((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt", {}).get("claims") or {}
        if not claims.get("sub"):
            raise AppError("UNAUTHORIZED", "로그인이 필요합니다.", 401)
        if method == "GET":
            return tension_control.status(repo)
        return tension_control.request_change(repo, rest.parse_body(event))
    if seg == ["settings", "tension-binding"]:
        if method == "GET":
            return tension_binding.get(repo)
        if method == "PUT":
            return tension_binding.bind(repo, rest.parse_body(event))
    if seg == ["settings", "piezo-bands"]:
        if method == "GET":
            return query_service.get_piezo_bands(repo)
        if method == "PUT":
            return command_service.update_piezo_bands(repo, rest.parse_body(event))

    # --- SMS recipients ---
    if seg == ["sms-recipients"]:
        if method == "GET":
            return query_service.list_sms_recipients(repo)
        if method == "POST":
            return command_service.create_sms_recipient(repo, rest.parse_body(event))
    if len(seg) == 2 and seg[0] == "sms-recipients":
        recipient_id = seg[1]
        if method == "GET":
            return query_service.get_sms_recipient(repo, recipient_id)
        if method == "PUT":
            return command_service.update_sms_recipient(repo, recipient_id, rest.parse_body(event))
        if method == "DELETE":
            return command_service.delete_sms_recipient(repo, recipient_id)

    # --- alert email recipients (SNS topic email subscriptions) ---
    if seg == ["email-recipients"]:
        if method == "GET":
            return email_recipients.list_recipients()
        if method == "POST":
            return email_recipients.add_recipient(rest.parse_body(event))
    if len(seg) == 2 and seg[0] == "email-recipients" and method == "DELETE":
        return email_recipients.remove_recipient(seg[1])

    # --- vessels ---
    if seg == ["vessels"]:
        if method == "GET":
            return query_service.list_vessels(repo)
        if method == "POST":
            return command_service.create_vessel(repo, rest.parse_body(event))
    # berthing workflow: attach/release mooring lines for a berthing session
    if len(seg) == 3 and seg[0] == "vessels" and method == "POST":
        if seg[2] == "berthing":
            return command_service.berth_vessel(repo, seg[1], rest.parse_body(event))
        if seg[2] == "departure":
            return command_service.depart_vessel(repo, seg[1])
    if len(seg) == 2 and seg[0] == "vessels":
        vessel_id = seg[1]
        if method == "GET":
            return query_service.get_vessel(repo, vessel_id)
        if method == "PUT":
            return command_service.update_vessel(repo, vessel_id, rest.parse_body(event))
        if method == "DELETE":
            return command_service.delete_vessel(repo, vessel_id)

    # --- sensor inventory + bollards (fixed shore attachment assets) ---
    if seg == ["sensors"] and method == "GET":
        return query_service.list_sensors(repo)

    if seg == ["bollards"]:
        if method == "GET":
            return query_service.list_bollards(repo)
        if method == "POST":
            return command_service.create_bollard(repo, rest.parse_body(event))
    if len(seg) == 2 and seg[0] == "bollards":
        bollard_id = seg[1]
        if method == "GET":
            return query_service.get_bollard(repo, bollard_id)
        if method == "PUT":
            return command_service.update_bollard(repo, bollard_id, rest.parse_body(event))
        if method == "DELETE":
            return command_service.delete_bollard(repo, bollard_id)

    raise AppError(ROUTE_NOT_FOUND, f"no route for {method} /{'/'.join(seg)}", 404)


def _serve_docs(method: str, path: str):
    """Serve Swagger UI (/docs) and the OpenAPI spec (/openapi.yaml) as raw HTTP."""
    if method != "GET":
        return None
    parts = [p for p in path.split("/") if p]
    last = parts[-1] if parts else ""
    if last == "docs":
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": apidocs_view.swagger_html(),
        }
    if last in ("openapi.yaml", "openapi.yml"):
        return {
            "statusCode": 200,
            "headers": {
                "Content-Type": "application/yaml; charset=utf-8",
                "Access-Control-Allow-Origin": "*",
            },
            "body": apidocs_view.openapi_yaml(),
        }
    return None


def handler(event, context=None):
    method = rest.get_method(event)

    # API docs are public, non-JSON responses (bypass the envelope).
    doc = _serve_docs(method, rest.get_path(event))
    if doc is not None:
        return doc

    request_id = new_request_id()
    repo = get_repository()
    try:
        data = _route(event, repo)
        status = 201 if method == "POST" else 200
        return rest.success(data, status_code=status, request_id=request_id)
    except AppError as exc:
        log.warning("rest error [%s]: %s", exc.code, exc.message)
        return rest.failure(exc, request_id=request_id)
    except Exception as exc:  # noqa: BLE001
        log.exception("unhandled REST error")
        return rest.unexpected(exc, request_id=request_id)
