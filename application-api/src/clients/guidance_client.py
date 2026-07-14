"""Synchronous client for the Response Guidance Lambda.

The backend owns persistence and every notification channel. The invoked
Lambda performs Knowledge Base retrieval and generation, then returns
``response-guidance.v1``.
"""
from __future__ import annotations

import json
import logging

from common import config

log = logging.getLogger(__name__)


def invoke(request: dict) -> dict:
    """Invoke the configured guidance Lambda and return its JSON object."""
    if not config.use_response_guidance():
        raise RuntimeError("RESPONSE_GUIDANCE_FUNCTION_NAME is not configured")

    import boto3

    client = boto3.client("lambda", region_name=config.AWS_REGION)
    response = client.invoke(
        FunctionName=config.RESPONSE_GUIDANCE_FUNCTION_NAME,
        InvocationType="RequestResponse",
        Payload=json.dumps(request, ensure_ascii=False).encode("utf-8"),
    )
    raw = response["Payload"].read()
    result = json.loads(raw.decode("utf-8") or "{}")
    if response.get("FunctionError"):
        raise RuntimeError(f"guidance Lambda failed: {result}")

    # Also tolerate a Lambda/API proxy envelope during local integration.
    if isinstance(result, dict) and "body" in result and "statusCode" in result:
        body = result.get("body")
        result = json.loads(body) if isinstance(body, str) else body
    if not isinstance(result, dict):
        raise RuntimeError("guidance Lambda returned a non-object payload")
    return result
