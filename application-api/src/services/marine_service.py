"""Live Busan port marine context (tide, wind, current) from KHOA open data.

One REST read fans out to two KHOA APIs for the configured tide station
(``KHOA_STATION``, default DT_0005 부산) and is cached per Lambda container for
``CACHE_TTL_SEC`` so the data.go.kr daily quota (10,000 calls/API on a dev key)
is never the limit. On an upstream failure the last good value is served with
``stale: true``.
"""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from clients import khoa_client
from common.errors import AppError
from services import north_port

log = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))
CACHE_TTL_SEC = 300
OBS_PATH = "dtRecent/GetDTRecentApiService"
TIDE_PATH = "tideFcstHghLw/GetTideFcstHghLwApiService"
TREND_WINDOW = timedelta(minutes=30)
TREND_DEADBAND_CM = 2.0
MARINE_UNAVAILABLE = "MARINE_UNAVAILABLE"

Fetch = Callable[[str, dict], list]

_cache: dict = {"at": 0.0, "value": None}


def _station() -> str:
    return os.environ.get("KHOA_STATION", "DT_0005")


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ts(value) -> datetime | None:
    """Parse a KHOA timestamp (any separators, minute precision) as KST."""
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) < 12:
        return None
    return datetime.strptime(digits[:12], "%Y%m%d%H%M").replace(tzinfo=KST)


def _ymd(d: datetime) -> str:
    return d.strftime("%Y%m%d")


def _latest_observations(fetch: Fetch, now: datetime) -> list[tuple[datetime, dict]]:
    """Yesterday + today at 10-min steps: covers the last 24 h for threshold crossings and post-midnight trend."""
    rows = []
    for day in (now - timedelta(days=1), now):
        rows += fetch(OBS_PATH, {"obsCode": _station(), "reqDate": _ymd(day), "min": 10, "numOfRows": 300})
    return sorted(((t, r) for r in rows if (t := _ts(r.get("obsrvnDt"))) and t <= now), key=lambda x: x[0])


def _next_tide(fetch: Fetch, now: datetime) -> dict | None:
    for day in (now, now + timedelta(days=1)):
        rows = fetch(TIDE_PATH, {"obsCode": _station(), "reqDate": _ymd(day), "numOfRows": 10})
        upcoming = sorted(((t, r) for r in rows if (t := _ts(r.get("predcDt"))) and t > now), key=lambda x: x[0])
        if upcoming:
            t, r = upcoming[0]
            kind = "HIGH" if int(_num(r.get("extrSe")) or 0) in (1, 3) else "LOW"
            return {"type": kind, "at": t.isoformat(), "levelCm": _num(r.get("predcTdlvVl"))}
    return None


def build(fetch: Fetch, now: datetime) -> dict:
    obs = _latest_observations(fetch, now)
    if not obs:
        raise RuntimeError("no recent observation")
    at, latest = obs[-1]
    tide = _num(latest.get("bscTdlvHgt"))
    trend = None
    earlier = [r for t, r in obs if t <= at - TREND_WINDOW]
    if tide is not None and earlier and (prev := _num(earlier[-1].get("bscTdlvHgt"))) is not None:
        delta = tide - prev
        trend = "RISING" if delta > TREND_DEADBAND_CM else "FALLING" if delta < -TREND_DEADBAND_CM else "STEADY"
    return {
        "source": "KHOA",
        "station": {
            "code": _station(),
            "name": latest.get("obsvtrNm"),
            "lat": _num(latest.get("lat")),
            "lon": _num(latest.get("lot")),
        },
        "observedAt": at.isoformat(),
        "tideCm": tide,
        "tideTrend": trend,
        "windSpeedMs": _num(latest.get("wspd")),
        "windDirDeg": _num(latest.get("wndrct")),
        "gustMs": _num(latest.get("maxMmntWspd")),
        "airTempC": _num(latest.get("artmp")),
        "pressureHpa": _num(latest.get("atmpr")),
        "waterTempC": _num(latest.get("wtem")),
        "currentSpeedMs": _num(latest.get("crsp")),
        "currentDirDeg": _num(latest.get("crdir")),
        "nextTide": _next_tide(fetch, now),
        "pilotage": north_port.pilotage_status(_num(latest.get("wspd")), _num(latest.get("maxMmntWspd"))),
        "pilotageEvents": north_port.wind_crossings(
            [(t, _num(r.get("wspd")), _num(r.get("maxMmntWspd"))) for t, r in obs if t >= now - timedelta(hours=24)]
        ),
        "fetchedAt": now.isoformat(),
        "stale": False,
    }


def marine_context(fetch: Fetch = khoa_client.get_items, clock: Callable[[], float] = time.time) -> dict:
    t = clock()
    if _cache["value"] and t - _cache["at"] < CACHE_TTL_SEC:
        return _cache["value"]
    try:
        value = build(fetch, datetime.fromtimestamp(t, KST))
    except Exception as exc:  # upstream/network/key errors all degrade the same way
        log.warning("marine context fetch failed: %s", exc)
        if _cache["value"]:
            return {**_cache["value"], "stale": True}
        raise AppError(MARINE_UNAVAILABLE, "부산항 해양 관측 데이터를 가져오지 못했습니다.", 503) from exc
    _cache.update(at=t, value=value)
    return value
