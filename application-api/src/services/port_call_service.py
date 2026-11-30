"""Real Busan North Port cargo vessels from MOF Port-MIS arrival/departure reports.

Arrivals of the last ``WINDOW_DAYS`` days are paged in (deGb=I), reduced to
cargo ships at North Port facilities, and split into vessels still in port and
recent arrival/departure events. Cached per container for ``CACHE_TTL_SEC``;
on upstream failure the last good value is served with ``stale: true``.
"""
from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Callable

from clients import port_mis_client
from common.errors import AppError
from services import marine_service, north_port, snapshot_store

log = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))
CACHE_TTL_SEC = 600
SNAPSHOT = "port-calls"
SNAPSHOT_MAX_AGE_SEC = 1800  # the sync refreshes every 10 min; older means it is failing, fetch live
WINDOW_DAYS = 14  # long-stay (72 h+) vessels need more than a week of arrivals; ~1,300 reports
MAX_PAGES = 40  # 2,000 reports; Busan files roughly 100 a day incl. barges
RECENT_HOURS = 24
PORT_CALLS_UNAVAILABLE = "PORT_CALLS_UNAVAILABLE"

# North Port facilities (계선시설명 substrings). "감만" also covers 신감만; 감천 is a different port area.
NORTH_PORT = ("신선대", "감만", "자성대", "우암", "중앙부두", "양곡", "북항")
OTHER_AREAS = ("감천", "남항", "다대포", "신항")  # e.g. "감천 중앙부두" must not pass the 중앙부두 keyword
CARGO = ("컨테이너", "산물", "벌크", "광석", "곡물", "석탄", "시멘트", "유조", "석유", "화학", "가스",
         "LPG", "LNG", "화물", "자동차", "냉동", "잡화", "목재", "철강", "중량물")
NOT_CARGO = ("부선", "예선", "어선", "작업", "급유", "급수", "통선", "관공", "여객")

Page = Callable[[int], tuple[list, int]]
_cache: dict = {"at": 0.0, "value": None}


def ship_kind(type_name: str) -> str:
    """Map a Port-MIS 선박종류명 to the twin's ShipKind."""
    if "컨테이너" in type_name:
        return "container"
    if any(k in type_name for k in ("유조", "석유", "화학", "가스", "LPG", "LNG")):
        return "tanker"
    if any(k in type_name for k in ("산물", "벌크", "광석", "곡물", "석탄", "시멘트")):
        return "bulk"
    return "generic"


def _dt(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def _int(value: str) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _pick(details: list[dict], kind: str) -> dict | None:
    rows = [d for d in details if d.get("etryndNm") == kind]
    final = [d for d in rows if d.get("reqstSeNm") == "최종"]
    return (final or rows or [None])[-1]


def summarize(calls: list[dict], now: datetime) -> dict:
    in_port, events, seen = [], [], set()
    since = now - timedelta(hours=RECENT_HOURS)
    for c in calls:
        key = (c.get("clsgn"), c.get("etryptYear"), c.get("etryptCo"))
        if key in seen:
            continue
        seen.add(key)
        type_name = c.get("vsslKndNm", "")
        if not any(k in type_name for k in CARGO) or any(k in type_name for k in NOT_CARGO):
            continue
        arrival = _pick(c.get("details", []), "입항")
        berth = arrival.get("laidupFcltyNm", "") if arrival else ""
        if not any(k in berth for k in NORTH_PORT) or any(k in berth for k in OTHER_AREAS):
            continue
        departure = _pick(c.get("details", []), "출항")
        arrived_at = _dt(arrival.get("etryptDt", ""))
        departed_at = _dt(departure.get("tkoffDt", "")) if departure else None
        vessel = {
            "callSign": c.get("clsgn"),
            "name": c.get("vsslNm"),
            "nationality": c.get("vsslNltyNm"),
            "type": type_name,
            "kind": ship_kind(type_name),
            "grossTonnage": _int(arrival.get("intrlGrtg") or arrival.get("grtg")),
            "berth": arrival.get("laidupFcltyNm"),
            "arrivedAt": arrived_at.isoformat() if arrived_at else None,
            "departureEta": (_dt(arrival.get("tkoffPrrrnDt", "")) or _dt((departure or {}).get("tkoffPrrrnDt", ""))),
        }
        vessel["departureEta"] = vessel["departureEta"].isoformat() if vessel["departureEta"] else None
        dims = north_port.estimate_dims(vessel["grossTonnage"])
        term = north_port.terminal_for(vessel["berth"])
        vessel["loaEstimateM"], vessel["beamEstimateM"] = dims or (None, None)
        vessel["terminal"] = term and {k: term[k] for k in ("name", "berthM", "seawardDeg")}
        vessel["berthCheck"] = north_port.berth_check(*(dims or (None, None)), term and term["berthM"])
        if arrived_at and arrived_at <= now and not (departed_at and departed_at <= now):
            hours = north_port.hours_between(arrived_at, now)
            in_port.append({**vessel, "hoursInPort": hours, "longStay": hours >= north_port.LONG_STAY_HOURS})
        if arrived_at and arrived_at <= now:
            events.append({**vessel, "event": "ARRIVAL", "at": arrived_at.isoformat()})
        if departed_at and departed_at <= now:
            events.append({**vessel, "event": "DEPARTURE", "at": departed_at.isoformat()})
    in_port.sort(key=lambda v: v["arrivedAt"] or "", reverse=True)
    events.sort(key=lambda e: e["at"], reverse=True)
    since_iso = since.replace(microsecond=0).isoformat()  # events carry second-precision +09:00 stamps
    recent = [e for e in events if e["at"] >= since_iso]
    return {"inPort": in_port, "recent": recent[:20], "events": events}


def _collect(page: Page) -> tuple[list[dict], bool]:
    """Page 1 gives totalCount; the rest are fetched 3 at a time (more parallel requests time out upstream)."""

    def once_more(n: int):
        try:
            return page(n)
        except Exception:  # one retry per page; a second failure fails the whole refresh
            return page(n)

    calls, total = once_more(1)
    calls = list(calls)
    pages = min(MAX_PAGES, -(-total // port_mis_client.PAGE_SIZE))
    if pages > 1:
        with ThreadPoolExecutor(max_workers=3) as pool:
            for rows, _ in pool.map(once_more, range(2, pages + 1)):
                calls.extend(rows)
    return calls, len(calls) < total


def build(page: Page, now: datetime) -> dict:
    calls, truncated = _collect(page)
    return {
        "source": "MOF_PORT_MIS",
        "portAuthority": {"code": os.environ.get("PORT_MIS_PRT_AG_CD", "020"), "name": "부산"},
        "window": {"from": (now - timedelta(days=WINDOW_DAYS - 1)).date().isoformat(), "to": now.date().isoformat()},
        **summarize(calls, now),
        "reportsScanned": len(calls),
        "truncated": truncated,
        "fetchedAt": now.isoformat(),
        "stale": False,
    }


def port_calls(page: Page | None = None, clock: Callable[[], float] = time.time, refresh: bool = False) -> dict:
    """Memory cache → stored snapshot → live Port-MIS. ``refresh`` (the scheduled sync) always goes live."""
    t = clock()
    if not refresh and _cache["value"] and t - _cache["at"] < CACHE_TTL_SEC:
        return _cache["value"]
    if not refresh and page is None:
        snap = snapshot_store.load(SNAPSHOT, SNAPSHOT_MAX_AGE_SEC, clock)
        if snap:
            _cache.update(at=snap[1], value=snap[0])  # expire with the snapshot's age, then look again
            return snap[0]
    now = datetime.fromtimestamp(t, KST)
    live = page is None
    if page is None:
        code = os.environ.get("PORT_MIS_PRT_AG_CD", "020")
        sde = (now - timedelta(days=WINDOW_DAYS - 1)).strftime("%Y%m%d")
        ede = now.strftime("%Y%m%d")
        page = lambda n: port_mis_client.fetch_page(code, sde, ede, n)  # noqa: E731
    try:
        value = build(page, now)
    except Exception as exc:  # upstream/network/key errors degrade the same way
        log.warning("port calls fetch failed: %s", exc)
        if _cache["value"]:
            return {**_cache["value"], "stale": True}
        raise AppError(PORT_CALLS_UNAVAILABLE, "부산항 입출항 신고 데이터를 가져오지 못했습니다.", 503) from exc
    _cache.update(at=t, value=value)
    if live:
        snapshot_store.save(SNAPSHOT, value, clock)
    return value


def port_calls_view() -> dict:
    """``port_calls`` plus live beam-wind exposure (marine cache) and the terminal table, without the log events."""
    value = port_calls()
    try:
        marine = marine_service.marine_context()
    except AppError:
        marine = None
    wind = marine and {k: marine.get(k) for k in ("windSpeedMs", "gustMs", "windDirDeg", "observedAt", "pilotage")}
    default = north_port.terminal_for(north_port.DEFAULT_TERMINAL)

    def exposed(v: dict) -> dict:
        seaward = (v.get("terminal") or default)["seawardDeg"]
        return {**v, "exposure": marine and north_port.exposure(marine.get("windSpeedMs"), marine.get("windDirDeg"), seaward)}

    out = {k: v for k, v in value.items() if k != "events"}
    out["inPort"] = [exposed(v) for v in value["inPort"]]
    out["wind"] = wind
    out["terminals"] = [north_port.terminal_for(t["key"]) for t in north_port.TERMINALS]
    out["defaultTerminal"] = north_port.DEFAULT_TERMINAL
    return out
