"""REST API Lambda entry point (API Gateway proxy).

A single router Lambda serving all ``/v1`` routes from the interface contract:

    GET  /v1/lines
    GET  /v1/lines/{lineId}
    GET  /v1/events                (query: lineId, riskLevel, limit)
    GET  /v1/events/{eventId}
    GET  /v1/dashboard/summary
    POST /v1/alerts/test           (body: {lineId?})
    POST /v1/events/{eventId}/ack

Consolidating into one router keeps the PoC simple; the documented per-route
Lambda split (app-query-lines / app-query-events / app-ack-event) can be
reintroduced later without changing the service layer.
"""
from __future__ import annotations

import logging

from common import rest
from common.errors import AppError, ROUTE_NOT_FOUND
from common.ids import new_request_id
from repositories.app_repository import get_repository
from services import query_service

log = logging.getLogger(__name__)


def _segments(path: str) -> list[str]:
    """Return path segments after an optional ``/v1`` (or stage) prefix."""
    parts = [p for p in path.split("/") if p]
    if parts and parts[0] == "v1":
        parts = parts[1:]
    return parts


def _route(event: dict, repo):
    method = rest.get_method(event)
    if method == "OPTIONS":
        return {}  # CORS preflight

    seg = _segments(rest.get_path(event))

    if method == "GET" and seg == ["lines"]:
        return query_service.list_lines(repo)
    if method == "GET" and len(seg) == 2 and seg[0] == "lines":
        return query_service.get_line(repo, seg[1])

    if method == "GET" and seg == ["events"]:
        limit = int(rest.query_param(event, "limit", "50") or 50)
        return query_service.list_events(
            repo,
            line_id=rest.query_param(event, "lineId"),
            risk_level=rest.query_param(event, "riskLevel"),
            limit=max(1, min(limit, 200)),
        )
    if method == "POST" and len(seg) == 3 and seg[0] == "events" and seg[2] == "ack":
        return query_service.ack_event(repo, seg[1])
    if method == "GET" and len(seg) == 2 and seg[0] == "events":
        return query_service.get_event(repo, seg[1])

    if method == "GET" and seg == ["dashboard", "summary"]:
        return query_service.dashboard_summary(repo)

    if method == "POST" and seg == ["alerts", "test"]:
        body = rest.parse_body(event)
        return query_service.send_test_alert(repo, line_id=body.get("lineId"))

    raise AppError(ROUTE_NOT_FOUND, f"no route for {method} /{'/'.join(seg)}", 404)


def handler(event, context=None):
    request_id = new_request_id()
    repo = get_repository()
    try:
        data = _route(event, repo)
        status = 201 if rest.get_method(event) == "POST" else 200
        return rest.success(data, status_code=status, request_id=request_id)
    except AppError as exc:
        log.warning("rest error [%s]: %s", exc.code, exc.message)
        return rest.failure(exc, request_id=request_id)
    except Exception as exc:  # noqa: BLE001
        log.exception("unhandled REST error")
        return rest.unexpected(exc, request_id=request_id)
