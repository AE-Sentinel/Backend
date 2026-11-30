"""Busan North Port control rules: pilotage weather criterion, beam-wind exposure,
long-stay mooring, berth length suitability (LOA + 1.5B) and wind threshold crossings.

Pure functions only; sources and approximations are documented in
docs/docs/operations/north-port-control.md.
"""
from __future__ import annotations

import math
from datetime import datetime

# 부산항도선사회 "도선중단의 기준" 1): 풍속 15 m/s 이상이면 도선 중단 가능.
PILOT_WIND_LIMIT_MS = 15.0
PILOT_WARN_RATIO = 0.8  # 12 m/s: "근접"
BEAM_FRACTION_HIGH = 0.7  # wind within ±45° of the beam
LONG_STAY_HOURS = 72  # container calls usually last 1-2 days; 3 days asks for a line check
BERTH_MARGINAL_RATIO = 0.9

# keyword in Port-MIS 계선시설명 -> quay length (m), berths, seaward normal bearing (deg, approx.)
# Lengths/berths: busanpilot.co.kr/harbor/quay/container, /harbor/quay/north (fetched 2026-11-24).
# shortcut: seaward bearings are map-read approximations (±20°), replace with surveyed quay headings when available.
TERMINALS: list[dict] = [
    {"key": "신감만", "name": "신감만부두", "quayM": 826, "berths": 4, "seawardDeg": 210},
    {"key": "자성대", "name": "자성대부두", "quayM": 1447, "berths": 5, "seawardDeg": 180},
    {"key": "신선대", "name": "신선대부두", "quayM": 1500, "berths": 5, "seawardDeg": 160},
    {"key": "감만", "name": "감만부두", "quayM": 1400, "berths": 4, "seawardDeg": 200},
    {"key": "양곡", "name": "양곡부두(5부두)", "quayM": 371, "berths": 1, "seawardDeg": 225},
]
DEFAULT_TERMINAL = "신선대"  # managed twin berths without a North Port name use this heading


def terminal_for(berth_name: str | None) -> dict | None:
    """Match the facility name before "(" first: "감만부두 4선석(신선대감만터미널)" is 감만, not 신선대;
    then the full name: "5부두 52선석(양곡부두)" is 양곡. 신감만 is listed before 감만 on purpose."""
    name = berth_name or ""
    for part in (name.split("(")[0], name):
        for t in TERMINALS:
            if t["key"] in part:
                return {**t, "berthM": round(t["quayM"] / t["berths"])}
    return None


def pilotage_status(wind_ms: float | None, gust_ms: float | None) -> dict:
    warn = PILOT_WIND_LIMIT_MS * PILOT_WARN_RATIO
    if wind_ms is None:
        status = "UNKNOWN"
    elif wind_ms >= PILOT_WIND_LIMIT_MS:
        status = "EXCEEDED"
    elif wind_ms >= warn or (gust_ms or 0) >= PILOT_WIND_LIMIT_MS:
        status = "APPROACHING"
    else:
        status = "NORMAL"
    return {"limitMs": PILOT_WIND_LIMIT_MS, "warnMs": warn, "status": status}


def exposure(wind_ms: float | None, wind_from_deg: float | None, seaward_deg: float) -> dict | None:
    """Beam-wind component for a ship lying along the quay.

    ``wind_from_deg`` is the meteorological direction (wind blows FROM it). The
    beam (crosswind) component is |cos| of the angle to the quay normal; wind
    coming from the land side pushes the ship off the quay and loads the lines.
    """
    if wind_ms is None or wind_from_deg is None:
        return None
    rel = math.radians(wind_from_deg - seaward_deg)
    fraction = abs(math.cos(rel))
    return {
        "beamMs": round(wind_ms * fraction, 1),
        "beamFraction": round(fraction, 2),
        "offBerth": math.cos(rel) < 0,  # from the landward side
        "high": fraction >= BEAM_FRACTION_HIGH,
    }


def estimate_dims(gross_tonnage: int | None) -> tuple[float, float] | None:
    """LOA ≈ 6.5·GT^(1/3) (fits feeders to 5k TEU within ~10%), beam as the twin's 0.16·LOA."""
    if not gross_tonnage or gross_tonnage <= 0:
        return None
    loa = min(400.0, max(40.0, 6.5 * gross_tonnage ** (1 / 3)))
    return round(loa), round(min(48.0, max(11.0, loa * 0.16)), 1)


def berth_check(loa: float | None, beam: float | None, berth_m: float | None) -> dict:
    """도선중단의 기준 6): 선석 길이 < LOA + 1.5B."""
    if not loa or not beam or not berth_m:
        return {"status": "UNKNOWN", "requiredM": None, "berthM": berth_m}
    required = round(loa + 1.5 * beam)
    status = "PASS" if berth_m >= required else "MARGINAL" if berth_m >= required * BERTH_MARGINAL_RATIO else "FAIL"
    return {"status": status, "requiredM": required, "berthM": berth_m}


def hours_between(start: datetime | None, end: datetime) -> float | None:
    return None if start is None else round((end - start).total_seconds() / 3600, 1)


def wind_crossings(series: list[tuple[datetime, float | None, float | None]]) -> list[dict]:
    """Status changes of ``pilotage_status`` along a (time, wind, gust) series sorted by time."""
    out, prev = [], None
    for at, wind, gust in series:
        status = pilotage_status(wind, gust)["status"]
        if status == "UNKNOWN":
            continue
        if prev is not None and status != prev:
            out.append({"at": at.isoformat(), "from": prev, "to": status, "windMs": wind, "gustMs": gust})
        prev = status
    return out
