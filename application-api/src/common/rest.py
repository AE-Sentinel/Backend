"""API Gateway proxy request/response helpers.

Supports both REST API (v1, ``httpMethod``/``path``) and HTTP API (v2,
``requestContext.http``) proxy event shapes. Responses use the standard
envelope defined in the interface contract:

    {"requestId": ..., "timestamp": ..., "data": ..., "error": null}
"""
from __future__ import annotations

import json
from typing import Any, Optional

from common.errors import AppError, INTERNAL_ERROR
from common.ids import new_request_id, utcnow_iso

_JSON_HEADERS = {
    "Content-Type": "application/json",
    # CORS is convenient for the React dashboard during PoC.
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "GET,POST,PUT,DELETE,OPTIONS",
}


def get_method(event: dict) -> str:
    if event.get("httpMethod"):
        return event["httpMethod"]
    return event.get("requestContext", {}).get("http", {}).get("method", "GET")


def get_path(event: dict) -> str:
    if event.get("path"):
        return event["path"]
    if event.get("rawPath"):
        return event["rawPath"]
    return event.get("requestContext", {}).get("http", {}).get("path", "/")


def path_param(event: dict, name: str) -> Optional[str]:
    return (event.get("pathParameters") or {}).get(name)


def query_param(event: dict, name: str, default: Optional[str] = None) -> Optional[str]:
    return (event.get("queryStringParameters") or {}).get(name, default)


def parse_body(event: dict) -> dict:
    body = event.get("body")
    if body is None or body == "":
        return {}
    if isinstance(body, (dict, list)):
        return body  # already parsed (e.g. direct/test invoke)
    try:
        return json.loads(body)
    except (ValueError, TypeError) as exc:
        raise AppError("INVALID_JSON", f"request body is not valid JSON: {exc}")


def _envelope(data: Any, error: Optional[dict], request_id: Optional[str]) -> dict:
    return {
        "requestId": request_id or new_request_id(),
        "timestamp": utcnow_iso(),
        "data": data,
        "error": error,
    }


def _proxy(status_code: int, payload: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers": _JSON_HEADERS,
        "body": json.dumps(payload, ensure_ascii=False),
    }


def success(data: Any, status_code: int = 200, request_id: Optional[str] = None) -> dict:
    return _proxy(status_code, _envelope(data, None, request_id))


def failure(error: AppError, request_id: Optional[str] = None) -> dict:
    return _proxy(error.status_code, _envelope(None, error.to_dict(), request_id))


def unexpected(exc: Exception, request_id: Optional[str] = None) -> dict:
    err = AppError(INTERNAL_ERROR, str(exc), status_code=500)
    return _proxy(500, _envelope(None, err.to_dict(), request_id))
