"""L1 end-to-end replay: feed a dataset session through the ingestion pipeline.

Replays one port-domain AE session as ae-feature-event.v2 events into
``ingest.handler`` (in-memory repo, local window model), and reports the
risk-level progression and alert dispatch — the end-to-end smoke test for the
window model + backend window assembly + temporal policy + snap-back + alert.

Usage:
    PYTHONPATH=<repo>/.vendor_ml \
      python3 backend/application-api/scripts/replay_session.py \
      --src ~/Downloads/port_bollard_ae_dataset.csv [--session Session_XX]
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

_SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, _SRC)


def _repo_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


# Force the local path: no AWS, use the port window artifact for inference.
os.environ.setdefault(
    "LOCAL_ML_MODEL_PATH",
    os.path.join(_repo_root(), "ml", "training-pipeline", "artifacts", "port-latest", "model_artifact.json"),
)
for name in ("SAGEMAKER_ENDPOINT", "SAGEMAKER_ASSUME_ROLE_ARN", "SNS_TOPIC_ARN",
             "BEDROCK_MODEL_ID", "WEBSOCKET_ENDPOINT", "LINES_TABLE", "EVENTS_TABLE",
             "ALERTS_TABLE", "CONNECTIONS_TABLE", "VESSELS_TABLE", "BOLLARDS_TABLE"):
    os.environ[name] = ""

vendor = os.path.join(_repo_root(), ".vendor_ml")
if os.path.isdir(vendor) and vendor not in sys.path:
    sys.path.insert(0, vendor)

import pandas as pd  # noqa: E402
from handlers import ingest  # noqa: E402
from repositories.app_repository import InMemoryAppRepository  # noqa: E402
import repositories.app_repository as repo_mod  # noqa: E402

BASE = datetime(2026, 7, 9, 0, 0, 0, tzinfo=timezone.utc)


def _iso(minutes: float) -> str:
    t = BASE + timedelta(minutes=float(minutes))
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def _event(row, i: int, line_id: str) -> dict:
    return {
        "schemaVersion": "1.0.0",
        "eventType": "ae.feature.detected",
        "eventId": f"evt-{line_id}-{i:05d}",
        "traceId": f"trc-{line_id}-{i:05d}",
        "occurredAt": _iso(row["Time_Minutes"]),
        "payload": {
            "siteId": "busan", "berthId": "PNC-1", "lineId": line_id,
            "features": {
                "amplitudeDbAe": float(row["Amplitude_dB_AE"]),
                "freqLowKhz": float(row["Freq_Low_kHz"]),
                "freqHighKhz": float(row["Freq_High_kHz"]),
                "durationMs": float(row["Duration_ms"]),
                "hitCount": float(row["Hit_Count"]),
                "snrDb": float(row["SNR_dB"]),
                "signalType": str(row["AE_Signal_Type"]),
            },
            "context": {
                "ambientNoiseDb": float(row["Ambient_Noise_dB"]),
                "rainMmh": float(row["Rain_mmh"]),
                "windMps": float(row["Wind_mps"]),
                "craneActive": int(row["Crane_Active"]),
                # optional rope spec → drives the snap-back radius
                "ropeMblKn": float(row["Rope_MBL_kN"]),
            },
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", default=os.path.expanduser("~/Downloads/port_bollard_ae_dataset.csv"))
    ap.add_argument("--session", default=None)
    args = ap.parse_args()

    df = pd.read_csv(args.src)
    if args.session is None:
        # first session that actually reaches 위험
        danger_sessions = df[df["DamageType"] == "위험"]["Session_ID"].unique()
        args.session = str(danger_sessions[0])
    sess = df[df["Session_ID"] == args.session].sort_values("Time_Minutes").reset_index(drop=True)
    line_id = args.session

    # fresh in-memory repo (no seed) for a clean line history
    repo = InMemoryAppRepository(seed=False)
    repo_mod._repository = repo

    counts = {"NORMAL": 0, "CAUTION": 0, "DANGER": 0}
    warming, alerts, transitions = 0, 0, []
    last_level = None
    first_danger_idx = None

    for i, row in sess.iterrows():
        res = ingest.handler(_event(row, i, line_id))
        if res.get("status") != "OK":
            continue
        out = res["result"]
        level = out["riskLevel"]
        if out.get("modelVersion") == "warming-up":
            warming += 1
        counts[level] = counts.get(level, 0) + 1
        if out.get("alertSent"):
            alerts += 1
        if level != last_level:
            transitions.append((i, level, round(out["riskScore"], 3), str(row["DamageType"])))
            last_level = level
        if level == "DANGER" and first_danger_idx is None:
            first_danger_idx = i

    print(f"session={line_id}  events={len(sess)}  "
          f"true dist={sess['DamageType'].value_counts().to_dict()}")
    print(f"warming-up events (< min window): {warming}")
    print(f"predicted level counts: {counts}")
    print(f"alerts dispatched: {alerts}")
    print("level transitions (event# → level, score, trueLabel):")
    for i, lvl, sc, tl in transitions:
        print(f"  #{i:4d} → {lvl:7} score={sc:.3f}  (true={tl})")

    ok = counts["DANGER"] > 0 and alerts > 0 and warming >= 1
    danger_line = repo.get_line(line_id)
    if danger_line and danger_line.snapbackZone:
        print(f"final snapback zone: {danger_line.snapbackZone.radiusMeters} m")
    print("\nL1 RESULT:", "PASS ✅" if ok else "FAIL ❌",
          "(위험 감지 + 알림 발송 + 웜업 처리 확인)")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
