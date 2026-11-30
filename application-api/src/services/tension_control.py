"""Authenticated, expiring threshold commands for the two-channel USB demo."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import json
import logging
import time
import uuid

from common.errors import AppError

DEVICE_ID = "factorypulse_gateway_01"
LINE_IDS = ("TENSION-S1", "TENSION-S2")
TOPIC = f"aesentinel/{DEVICE_ID}/tension/config/set"
ENDPOINT = "https://a1jo5mo5y43cwq-ats.iot.ap-northeast-2.amazonaws.com"
SCHEMA = "tension.thresholds.command.v1"
TTL_MS = 15000
log = logging.getLogger(__name__)


def values(body):
    if not isinstance(body, list) or len(body) != 2:
        raise AppError("INVALID_THRESHOLDS", "센서 1·2의 켜짐/꺼짐 값을 모두 입력해 주세요.")
    result = []
    for i, pair in enumerate(body, 1):
        if not isinstance(pair, dict) or set(pair) != {"on", "off"}:
            raise AppError("INVALID_THRESHOLDS", f"센서 {i} 역치 형식이 잘못되었습니다.")
        on, off = pair["on"], pair["off"]
        if type(on) is not int or type(off) is not int or not (100 <= on <= 1000000 and 0 <= off < on):
            raise AppError("INVALID_THRESHOLDS", f"센서 {i}: 켜짐은 100~1,000,000, 꺼짐은 0 이상이며 켜짐보다 작아야 합니다.")
        result.append({"on": on, "off": off})
    return result


def status(repo, *, now_ms=None):
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    channels = []
    for i, line_id in enumerate(LINE_IDS, 1):
        line = repo.get_line(line_id)
        t = (line.tension or {}) if line else {}
        try:
            dt = datetime.fromisoformat(t.get("observedAt", "").replace("Z", "+00:00"))
            age = now_ms - int(dt.timestamp() * 1000) if dt.tzinfo else 1e30
        except (ValueError, TypeError):
            age = 1e30
        online = (t.get("deviceId") == DEVICE_ID and t.get("channel") == i
                  and t.get("transport") == "USB" and t.get("link") == "OK" and -5000 <= age <= 5000)
        channels.append({"channel": i, "lineId": line_id, "online": online,
                         **{k: t.get(k) for k in ("onCount", "offCount", "change", "state", "deviceState", "armed", "relay", "observedAt")}})
    return {"deviceId": DEVICE_ID, "online": all(c["online"] for c in channels),
            "serverTimeMs": now_ms, "channels": channels}


@lru_cache(maxsize=1)
def _iot():
    import boto3
    return boto3.client("iot-data", region_name="ap-northeast-2", endpoint_url=ENDPOINT)


def request_change(repo, body, *, now_ms=None, client=None):
    if not isinstance(body, dict) or set(body) != {"values", "expected"}:
        raise AppError("INVALID_THRESHOLDS", "요청에는 values와 expected가 필요합니다.")
    desired, expected = values(body["values"]), values(body["expected"])
    current = status(repo, now_ms=now_ms)
    if not current["online"]:
        raise AppError("GATEWAY_OFFLINE", "USB 센서 수신이 끊겼습니다. 게이트웨이 연결 후 다시 적용해 주세요.", 409)
    actual = [{"on": c["onCount"], "off": c["offCount"]} for c in current["channels"]]
    if expected != actual:
        raise AppError("THRESHOLDS_CHANGED", "현재 역치가 변경되었습니다. 최신 값을 확인한 뒤 다시 적용해 주세요.", 409)
    if desired == actual:
        return {"status": "ALREADY_APPLIED", "values": actual, "deviceId": DEVICE_ID}
    now = current["serverTimeMs"]
    command = {"schemaVersion": SCHEMA, "deviceId": DEVICE_ID, "requestId": str(uuid.uuid4()),
               "issuedAtMs": now, "expiresAtMs": now + TTL_MS, "values": desired}
    try:
        (client or _iot()).publish(topic=TOPIC, qos=1, retain=False, payload=json.dumps(command).encode("utf-8"))
    except Exception:
        log.exception("Tension command publish failed")
        raise AppError("COMMAND_SEND_FAILED", "역치 명령을 보내지 못했습니다. 잠시 후 다시 시도해 주세요.", 502) from None
    log.info("Tension threshold request %s for %s", command["requestId"], DEVICE_ID)
    return {**command, "status": "REQUESTED"}
