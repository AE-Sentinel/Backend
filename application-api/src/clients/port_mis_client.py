"""MOF Port-MIS vessel arrival/departure reports (해양수산부 선박운항정보) via data.go.kr.

Same data.go.kr service key as the KHOA client. The API only answers XML.
"""
from __future__ import annotations

import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from clients import khoa_client

URL = "https://apis.data.go.kr/1192000/VsslEtrynd5/Info5"
PAGE_SIZE = 50  # API maximum


def _text(el: ET.Element, tag: str) -> str:
    return (el.findtext(tag) or "").strip()


def parse(xml_text: str) -> tuple[list[dict], int]:
    """Return (calls, totalCount). Each call carries its ``details`` list."""
    root = ET.fromstring(xml_text)
    code = (root.findtext("./header/resultCode") or root.findtext(".//returnReasonCode") or "").strip()
    if code not in ("00", "0"):
        msg = root.findtext("./header/resultMsg") or root.findtext(".//returnAuthMsg") or ""
        raise RuntimeError(f"Port-MIS resultCode={code} {msg}".strip())
    calls = []
    for item in root.iterfind("./body/items/item"):
        call = {child.tag: (child.text or "").strip() for child in item if child.tag != "details"}
        call["details"] = [
            {d.tag: (d.text or "").strip() for d in detail} for detail in item.iterfind("./details/detail")
        ]
        calls.append(call)
    total = int(_text(root, "./body/totalCount") or 0)
    return calls, total


def fetch_page(prt_ag_cd: str, sde: str, ede: str, page: int, timeout: float = 10.0) -> tuple[list[dict], int]:
    query = urllib.parse.urlencode(
        {
            "serviceKey": khoa_client.service_key(),
            "pageNo": page,
            "numOfRows": PAGE_SIZE,
            "prtAgCd": prt_ag_cd,
            "sde": sde,
            "ede": ede,
            "deGb": "I",
        }
    )
    with urllib.request.urlopen(f"{URL}?{query}", timeout=timeout) as res:
        return parse(res.read().decode("utf-8"))
