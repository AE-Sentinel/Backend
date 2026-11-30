"""KHOA (국립해양조사원) open-data API client via data.go.kr.

The service key (the portal's "Decoding" key) lives in the SSM SecureString named
by ``DATA_GO_KR_KEY_PARAM`` and is read once per Lambda container.
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request

BASE_URL = "https://apis.data.go.kr/1192136"

_service_key: str | None = None


def service_key() -> str:
    global _service_key
    if _service_key is None:
        import boto3

        name = os.environ["DATA_GO_KR_KEY_PARAM"]
        param = boto3.client("ssm").get_parameter(Name=name, WithDecryption=True)
        _service_key = param["Parameter"]["Value"]
    return _service_key


def parse_items(raw: dict) -> list[dict]:
    """Return ``body.items.item`` as a list; raise on a non-success result code."""
    root = raw.get("response", raw)
    header = root.get("header") or {}
    code = str(header.get("resultCode", ""))
    if code not in ("00", "0"):
        raise RuntimeError(f"KHOA resultCode={code} {header.get('resultMsg', '')}".strip())
    items = (root.get("body") or {}).get("items") or {}
    item = items.get("item") if isinstance(items, dict) else items
    if not item:
        return []
    return item if isinstance(item, list) else [item]


def get_items(path: str, params: dict, timeout: float = 4.0) -> list[dict]:
    query = urllib.parse.urlencode(
        {"serviceKey": service_key(), "type": "json", "pageNo": 1, **params}
    )
    with urllib.request.urlopen(f"{BASE_URL}/{path}?{query}", timeout=timeout) as res:
        # Key errors come back as XML even with type=json; the JSON parse error then counts as a failed call.
        return parse_items(json.loads(res.read().decode("utf-8")))
