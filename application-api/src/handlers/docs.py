"""Public API-docs Lambda: serves Swagger UI (/docs) and the OpenAPI spec.

Kept separate from the REST router so these routes can opt out of the Cognito
JWT authorizer (they are public) while all /v1 routes stay protected.
"""
from __future__ import annotations

from apidocs import view


def _path(event: dict) -> str:
    return (
        event.get("rawPath")
        or event.get("requestContext", {}).get("http", {}).get("path", "")
        or event.get("path", "")
    )


def handler(event, context=None):
    path = _path(event)
    if path.endswith(("openapi.yaml", "openapi.yml")):
        return {
            "statusCode": 200,
            "headers": {
                "Content-Type": "application/yaml; charset=utf-8",
                "Access-Control-Allow-Origin": "*",
            },
            "body": view.openapi_yaml(),
        }
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "text/html; charset=utf-8"},
        "body": view.swagger_html(),
    }
