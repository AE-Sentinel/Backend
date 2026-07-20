"""Runtime configuration.

Values are read from environment variables so the same code runs both in AWS
Lambda and locally. When AWS resources are not configured (local / PoC), the
clients and repository fall back to in-memory mock behaviour.
"""
from __future__ import annotations

import os


def _load_dotenv() -> None:
    """Load a local ``.env`` file into ``os.environ`` (local dev convenience).

    Dependency-free. Existing environment variables always win, so values set
    in the AWS Lambda console take precedence and this is a no-op in Lambda
    (no .env file is packaged). Looks for ``.env`` at the application-api root
    and in the current working directory.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    app_root = os.path.abspath(os.path.join(here, "..", ".."))  # src/common -> application-api
    for candidate in (os.path.join(app_root, ".env"), os.path.join(os.getcwd(), ".env")):
        if not os.path.isfile(candidate):
            continue
        try:
            with open(candidate, "r", encoding="utf-8") as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    key = key.strip()
                    value = value.strip().strip('"').strip("'")
                    if key and key not in os.environ:
                        os.environ[key] = value
        except OSError:
            pass


_load_dotenv()


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# --- DynamoDB tables (Application domain) ------------------------------------
LINES_TABLE = _get("LINES_TABLE")
EVENTS_TABLE = _get("EVENTS_TABLE")
ALERTS_TABLE = _get("ALERTS_TABLE")
CONNECTIONS_TABLE = _get("CONNECTIONS_TABLE")
VESSELS_TABLE = _get("VESSELS_TABLE")
BOLLARDS_TABLE = _get("BOLLARDS_TABLE")
SMS_RECIPIENTS_TABLE = _get("SMS_RECIPIENTS_TABLE")
SETTINGS_TABLE = _get("SETTINGS_TABLE")

# --- IoT device registry (administrator sensor picker) ----------------------
IOT_SENSOR_DISCOVERY_ENABLED = _get("IOT_SENSOR_DISCOVERY_ENABLED", "false").lower()

# --- ML inference (same team account; AssumeRole only if endpoint is elsewhere)
SAGEMAKER_ENDPOINT = _get("SAGEMAKER_ENDPOINT")
SAGEMAKER_ASSUME_ROLE_ARN = _get("SAGEMAKER_ASSUME_ROLE_ARN")
LOCAL_ML_MODEL_PATH = _get("LOCAL_ML_MODEL_PATH")

# --- Notification / realtime -------------------------------------------------
SNS_TOPIC_ARN = _get("SNS_TOPIC_ARN")
WEBSOCKET_ENDPOINT = _get("WEBSOCKET_ENDPOINT")  # https://xxxx.execute-api.../stage

# --- GenAI (Bedrock) ---------------------------------------------------------
BEDROCK_MODEL_ID = _get("BEDROCK_MODEL_ID")
RESPONSE_GUIDANCE_FUNCTION_NAME = _get("RESPONSE_GUIDANCE_FUNCTION_NAME")

AWS_REGION = _get("AWS_REGION") or _get("AWS_DEFAULT_REGION") or "ap-northeast-2"


def use_dynamodb() -> bool:
    """True when the core DynamoDB tables are configured."""
    return bool(LINES_TABLE and EVENTS_TABLE)


def use_sagemaker() -> bool:
    return bool(SAGEMAKER_ENDPOINT)


def use_local_ml_model() -> bool:
    return bool(LOCAL_ML_MODEL_PATH)


def use_sns() -> bool:
    return bool(SNS_TOPIC_ARN)


def use_bedrock() -> bool:
    return bool(BEDROCK_MODEL_ID)


def use_response_guidance() -> bool:
    return bool(RESPONSE_GUIDANCE_FUNCTION_NAME)


def use_websocket() -> bool:
    return bool(WEBSOCKET_ENDPOINT and CONNECTIONS_TABLE)


def iot_sensor_discovery_enabled() -> bool:
    return IOT_SENSOR_DISCOVERY_ENABLED in ("1", "true", "yes", "on")
