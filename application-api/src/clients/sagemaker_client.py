"""SageMaker runtime client.

When a real endpoint is configured (``SAGEMAKER_ENDPOINT``) the request is sent
via ``sagemaker-runtime:InvokeEndpoint`` using same-account IAM (the endpoint
lives in the same team account). An assumed role is used only if
``SAGEMAKER_ASSUME_ROLE_ARN`` is set for an endpoint in another account.
Otherwise a deterministic mock classifier is used so the full pipeline runs
locally for the PoC.
"""
from __future__ import annotations

import json
import logging
import math
import time

from common import config
from models import contracts, records

log = logging.getLogger(__name__)


def invoke(request: dict) -> dict:
    """Send an inference-request.v1 and return an inference-response.v1 dict."""
    if config.use_sagemaker():
        return _invoke_endpoint(request)
    return _mock_predict(request)


def _invoke_endpoint(request: dict) -> dict:
    import boto3  # imported lazily so local runs need no AWS SDK creds

    if config.SAGEMAKER_ASSUME_ROLE_ARN:
        sts = boto3.client("sts", region_name=config.AWS_REGION)
        creds = sts.assume_role(
            RoleArn=config.SAGEMAKER_ASSUME_ROLE_ARN,
            RoleSessionName="ae-sentinel-inference",
        )["Credentials"]
        runtime = boto3.client(
            "sagemaker-runtime",
            region_name=config.AWS_REGION,
            aws_access_key_id=creds["AccessKeyId"],
            aws_secret_access_key=creds["SecretAccessKey"],
            aws_session_token=creds["SessionToken"],
        )
    else:
        runtime = boto3.client("sagemaker-runtime", region_name=config.AWS_REGION)

    started = time.time()
    resp = runtime.invoke_endpoint(
        EndpointName=config.SAGEMAKER_ENDPOINT,
        ContentType="application/json",
        Body=json.dumps(request).encode("utf-8"),
    )
    body = json.loads(resp["Body"].read().decode("utf-8"))
    body.setdefault("inferenceMs", round((time.time() - started) * 1000, 1))
    body.setdefault("requestId", request.get("requestId", ""))
    body.setdefault("traceId", request.get("traceId", ""))
    return body


def _softmax(xs):
    m = max(xs)
    exps = [math.exp(x - m) for x in xs]
    total = sum(exps)
    return [e / total for e in exps]


def _mock_predict(request: dict) -> dict:
    """Deterministic proxy classifier for local/PoC runs.

    Higher amplitude/energy/frequency/tension push probability mass toward
    DANGER. This is NOT the real model - it only exercises the pipeline.
    """
    started = time.time()
    mi = request.get("modelInput", {})

    amp = min(float(mi.get("peakAmplitude", 0.0)), 1.0)
    energy = min(float(mi.get("energy", 0.0)) / 30.0, 1.0)
    freq = min(float(mi.get("dominantFrequencyHz", 0.0)) / 8000.0, 1.0)
    tension = min(float(mi.get("tensionEstimateKn", 0.0)) / 250.0, 1.0)

    score = 0.35 * amp + 0.30 * energy + 0.15 * freq + 0.20 * tension
    score = max(0.0, min(1.0, score))

    # Class centres on the 0..1 severity axis, converted to probabilities.
    centres = {records.NORMAL: 0.15, records.CAUTION: 0.5, records.DANGER: 0.9}
    logits = [-abs(score - c) * 6.0 for c in centres.values()]
    probs = _softmax(logits)
    class_probs = {level: round(p, 3) for level, p in zip(centres.keys(), probs)}

    risk_level = max(class_probs, key=class_probs.get)
    return {
        "schemaVersion": contracts.SCHEMA_VERSION,
        "requestId": request.get("requestId", ""),
        "traceId": request.get("traceId", ""),
        "riskLevel": risk_level,
        "riskScore": round(class_probs[records.DANGER], 3),
        "classProbabilities": class_probs,
        "modelVersion": "ae-model-mock-v1",
        "inferenceMs": round((time.time() - started) * 1000, 2),
    }
