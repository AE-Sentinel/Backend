"""Recent-event window feature assembly for the port-domain AE model.

The deployed model classifies the *recent event stream* on one mooring line,
not a single AE hit. This module rebuilds the last-W events into the exact
feature vector the model was trained on (ml/training-pipeline/port_window_features).

Contract is frozen and versioned: ``WINDOW_SPEC_VERSION`` here MUST match the
training artifact's ``featureSpec.windowSpecVersion``. Two copies (train side in
ml, serve side here) is deliberate — the split Backend repo carries no ml/ code,
and the two repos agree via this versioned contract rather than a code import.
"""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional

WINDOW_SPEC_VERSION = "1.0.0"
WINDOW_SIZE = 12
MIN_EVENTS = 3

WINDOW_FEATURES: List[str] = [
    "amp_mean", "amp_max",
    "snr_mean", "snr_max",
    "hit_sum", "hit_max",
    "dur_max",
    "n_low", "n_med", "n_high", "n_lhf",
    "fhigh_max",
    "rate",
    "noise", "rain", "wind", "crane",
]

SIGNAL_LOW = "Low amplitude"
SIGNAL_LHF = "Low to high frequency"
SIGNAL_MED = "Medium amplitude"
SIGNAL_HIGH = "High amplitude"

# Per-event raw AE keys the edge sends (camelCase, ae-feature-event.v2).
# features:  amplitudeDbAe, freqLowKhz, freqHighKhz, durationMs, hitCount, snrDb, signalType
# context:   ambientNoiseDb, rainMmh, windMps, craneActive


class _Ev:
    __slots__ = ("t", "amp", "snr", "hit", "dur", "fhigh", "sig",
                 "noise", "rain", "wind", "crane")

    def __init__(self, t, src: dict):
        self.t = t
        self.amp = float(src.get("amplitudeDbAe", 0.0))
        self.snr = float(src.get("snrDb", 0.0))
        self.hit = float(src.get("hitCount", 0.0))
        self.dur = float(src.get("durationMs", 0.0))
        self.fhigh = float(src.get("freqHighKhz", 0.0))
        self.sig = str(src.get("signalType", ""))
        self.noise = float(src.get("ambientNoiseDb", 0.0))
        self.rain = float(src.get("rainMmh", 0.0))
        self.wind = float(src.get("windMps", 0.0))
        self.crane = float(src.get("craneActive", 0.0))


def _minutes(occurred_at: str) -> float:
    """ISO 8601 (…Z) → epoch minutes. Falls back to 0 on parse failure."""
    try:
        iso = occurred_at.replace("Z", "+00:00")
        return datetime.fromisoformat(iso).timestamp() / 60.0
    except (ValueError, AttributeError):
        return 0.0


def _vector(events: List[_Ev]) -> Optional[List[float]]:
    if len(events) < MIN_EVENTS:
        return None
    win = events[-WINDOW_SIZE:]
    cur = win[-1]
    amps = [e.amp for e in win]
    snrs = [e.snr for e in win]
    hits = [e.hit for e in win]
    durs = [e.dur for e in win]
    fhis = [e.fhigh for e in win]
    span = cur.t - win[0].t
    rate = len(win) / span if span > 1e-6 else float(len(win))
    values = {
        "amp_mean": sum(amps) / len(amps),
        "amp_max": max(amps),
        "snr_mean": sum(snrs) / len(snrs),
        "snr_max": max(snrs),
        "hit_sum": sum(hits),
        "hit_max": max(hits),
        "dur_max": max(durs),
        "n_low": float(sum(1 for e in win if e.sig == SIGNAL_LOW)),
        "n_med": float(sum(1 for e in win if e.sig == SIGNAL_MED)),
        "n_high": float(sum(1 for e in win if e.sig == SIGNAL_HIGH)),
        "n_lhf": float(sum(1 for e in win if e.sig == SIGNAL_LHF)),
        "fhigh_max": max(fhis),
        "rate": rate,
        "noise": cur.noise,
        "rain": cur.rain,
        "wind": cur.wind,
        "crane": cur.crane,
    }
    return [float(values[name]) for name in WINDOW_FEATURES]


def assemble(repo, evt) -> Optional[dict]:
    """Assemble the model input for ``evt`` from the recent event stream.

    Pulls up to ``WINDOW_SIZE-1`` prior events on the same line (the current
    event is not stored yet), orders them chronologically, appends the current
    event, and computes the window vector. Returns ``{feature: value}`` or
    ``None`` when the line has fewer than ``MIN_EVENTS`` events (warming up).
    """
    prior = repo.list_events(line_id=evt.lineId, limit=WINDOW_SIZE - 1)
    # list_events is newest-first → oldest-first for chronological windowing.
    prior_sorted = sorted(prior, key=lambda e: e.occurredAt)
    events: List[_Ev] = [
        _Ev(_minutes(e.occurredAt), {**(e.features or {}), **(e.context or {})})
        for e in prior_sorted
    ]
    events.append(_Ev(_minutes(evt.occurredAt), {**evt.features, **evt.context}))

    vec = _vector(events)
    if vec is None:
        return None
    return dict(zip(WINDOW_FEATURES, vec))
