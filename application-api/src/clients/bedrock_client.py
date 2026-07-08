"""Amazon Bedrock client for generating field alert text.

Per the contract, Bedrock only phrases alerts from the deterministic physics
result - it never computes coordinates. When Bedrock is not configured a
template string is returned so the pipeline stays fully functional locally.
"""
from __future__ import annotations

import json
import logging

from common import config

log = logging.getLogger(__name__)


def _template(line_id: str, radius_meters: float) -> str:
    return (
        f"{line_id} 계류삭 파단 위험이 감지되었습니다. "
        f"반경 약 {radius_meters}m 스냅백 위험구역 밖으로 즉시 대피하십시오."
    )


def generate_alert_message(line_id: str, risk_level: str, radius_meters: float) -> str:
    """Return a short Korean field-alert sentence for the given danger event."""
    if not config.use_bedrock():
        return _template(line_id, radius_meters)

    try:
        import boto3

        runtime = boto3.client("bedrock-runtime", region_name=config.AWS_REGION)
        prompt = (
            "너는 산업안전 관제 시스템의 경보 문안 생성기다. "
            "물리 좌표나 반경을 새로 계산하지 말고, 주어진 값만 사용해 "
            "한국어 한 문장으로 현장 작업자용 대피 경보를 작성하라.\n"
            f"라인: {line_id}, 위험도: {risk_level}, 위험반경: {radius_meters}m"
        )
        body = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 200,
            "messages": [{"role": "user", "content": prompt}],
        }
        resp = runtime.invoke_model(
            modelId=config.BEDROCK_MODEL_ID,
            body=json.dumps(body),
        )
        payload = json.loads(resp["body"].read())
        return payload["content"][0]["text"].strip()
    except Exception as exc:  # noqa: BLE001 - never let alert phrasing break safety path
        log.warning("Bedrock generation failed, using template: %s", exc)
        return _template(line_id, radius_meters)
