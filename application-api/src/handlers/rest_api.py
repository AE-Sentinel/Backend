"""REST API Lambda entry point (API Gateway proxy).

A single router Lambda serving all ``/v1`` routes plus self-hosted API docs.

    Lines    GET/POST         /v1/lines
             GET/PUT/DELETE   /v1/lines/{lineId}
    Events   GET/POST         /v1/events            (GET query: lineId, riskLevel, limit)
             GET/PUT/DELETE   /v1/events/{eventId}
             POST             /v1/events/{eventId}/ack
    Dashboard GET             /v1/dashboard/summary
    Alerts   GET              /v1/alerts            (query: limit)
             GET/DELETE       /v1/alerts/{alertId}
             POST             /v1/alerts/test
    Vessels  GET/POST         /v1/vessels
             GET/PUT/DELETE   /v1/vessels/{vesselId}
             POST             /v1/vessels/{vesselId}/berthing   (접안: 라인 자동 귀속)
             POST             /v1/vessels/{vesselId}/departure  (출항: 라인 해제)
    Bollards GET/POST         /v1/bollards          (안벽 고정 센서 자산)
             GET/PUT/DELETE   /v1/bollards/{bollardId}
             POST             /v1/bollards/{bollardId}/sensor  (첫 1회 센서 연동/가상 모드)
    Docs     GET              /docs                 (Swagger UI)
             GET              /openapi.yaml         (OpenAPI spec)

Reads come from query_service, writes from command_service - all against the
repository only (never IoT/ML directly).
"""
from __future__ import annotations

import logging

from apidocs import view as apidocs_view
from common import rest
from common.errors import AppError, ROUTE_NOT_FOUND
from common.ids import new_request_id
from repositories.app_repository import get_repository
from services import command_service, query_service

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

    # --- alerts ---
    if seg == ["alerts", "test"] and method == "POST":
        body = rest.parse_body(event)
        return query_service.send_test_alert(repo, line_id=body.get("lineId"))
    if seg == ["alerts"] and method == "GET":
        return query_service.list_alerts(repo, _events_limit(event))
    if len(seg) == 2 and seg[0] == "alerts":
        alert_id = seg[1]
        if method == "GET":
            return query_service.get_alert(repo, alert_id)
        if method == "DELETE":
            return command_service.delete_alert(repo, alert_id)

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

    # --- bollards (fixed shore assets carrying the sensors) ---
    if seg == ["bollards"]:
        if method == "GET":
            return query_service.list_bollards(repo)
        if method == "POST":
            return command_service.create_bollard(repo, rest.parse_body(event))
    # one-time sensor onboarding (첫 1회 센서 연동 / 가상 모드 선택)
    if len(seg) == 3 and seg[0] == "bollards" and seg[2] == "sensor" and method == "POST":
        return command_service.provision_bollard_sensor(repo, seg[1], rest.parse_body(event))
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
