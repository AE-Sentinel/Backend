"""Build local demo scenarios from the trained proxy-model artifact.

The goal is not to invent synthetic values by hand. Instead, local demos should
replay in-distribution proxy examples so the backend policy layer can be
validated without being dominated by train/serve scale mismatch.
"""
from __future__ import annotations

import json
import os
from typing import Any

from clients import sagemaker_client
from common import config

_DEFAULT_TENSION_BY_SCENARIO = {
    "normal": 70.0,
    "caution": 140.0,
    "danger": 220.0,
}


def _load_local_artifact() -> dict | None:
    if not config.use_local_ml_model():
        return None
    try:
        with open(config.LOCAL_ML_MODEL_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except OSError:
        return None


def _core_examples(artifact: dict) -> list[dict]:
    model = artifact.get("model") or {}
    examples = model.get("coreExamples") or []
    return [example for example in examples if isinstance(example, dict) and "features" in example]


def _feature_stats(examples: list[dict]) -> dict[str, dict[str, float]]:
    stats: dict[str, dict[str, float]] = {}
    if not examples:
        return stats
    names = list(examples[0]["features"].keys())
    for name in names:
        values = [float(example["features"][name]) for example in examples]
        stats[name] = {"min": min(values), "max": max(values)}
    density = [
        float(example["features"]["energy"]) / max(float(example["features"]["durationMs"]), 1e-6)
        for example in examples
    ]
    stats["energyDensity"] = {"min": min(density), "max": max(density)}
    return stats


def _normalize(value: float, minimum: float, maximum: float) -> float:
    span = max(maximum - minimum, 1e-6)
    return min(1.0, max(0.0, (value - minimum) / span))


def _estimate_rms(feature_map: dict[str, float], stats: dict[str, dict[str, float]]) -> float:
    amp = _normalize(
        float(feature_map["peakAmplitude"]),
        stats["peakAmplitude"]["min"],
        stats["peakAmplitude"]["max"],
    )
    density_value = float(feature_map["energy"]) / max(float(feature_map["durationMs"]), 1e-6)
    density = _normalize(
        density_value,
        stats["energyDensity"]["min"],
        stats["energyDensity"]["max"],
    )
    rms = 0.04 + 0.40 * amp + 0.45 * density
    return round(min(0.98, max(0.02, rms)), 3)


def _score_example(feature_map: dict[str, float], tension_kn: float) -> dict[str, Any]:
    request = {
        "schemaVersion": "1.0.0",
        "requestId": "demo-scenario-score",
        "traceId": "demo-scenario-score",
        "eventId": "demo-scenario-score",
        "modelInput": {
            "peakAmplitude": float(feature_map["peakAmplitude"]),
            "energy": float(feature_map["energy"]),
            "dominantFrequencyHz": float(feature_map["dominantFrequencyHz"]),
            "riseTimeMs": float(feature_map["riseTimeMs"]),
            "durationMs": float(feature_map["durationMs"]),
            "tensionEstimateKn": float(tension_kn),
            "temperatureC": float(feature_map["temperatureC"]),
            "humidityPct": float(feature_map["humidityPct"]),
        },
    }
    response = sagemaker_client.invoke(request)
    return {
        "riskLevel": response.get("riskLevel", "NORMAL"),
        "riskScore": float(response.get("riskScore", 0.0)),
    }


def _profile_from_example(example: dict, scenario: str, stats: dict[str, dict[str, float]]) -> dict[str, Any]:
    feature_map = {key: float(value) for key, value in example["features"].items()}
    tension_kn = _DEFAULT_TENSION_BY_SCENARIO[scenario]
    scored = _score_example(feature_map, tension_kn)
    return {
        "scenario": scenario,
        "exampleId": example.get("exampleId", ""),
        "sourceDamageType": int(example.get("damageType", -1)),
        "expectedRiskLevel": scored["riskLevel"],
        "expectedRiskScore": round(scored["riskScore"], 3),
        "features": {
            "rms": _estimate_rms(feature_map, stats),
            "peakAmplitude": round(float(feature_map["peakAmplitude"]), 6),
            "energy": round(float(feature_map["energy"]), 6),
            "dominantFrequencyHz": round(float(feature_map["dominantFrequencyHz"]), 6),
            "riseTimeMs": round(float(feature_map["riseTimeMs"]), 6),
            "durationMs": round(float(feature_map["durationMs"]), 6),
        },
        "context": {
            "materialType": "synthetic-rope-proxy",
            "tensionEstimateKn": tension_kn,
            "temperatureC": round(float(feature_map["temperatureC"]), 6),
            "humidityPct": round(float(feature_map["humidityPct"]), 6),
        },
    }


def _select_best_example(
    examples: list[dict],
    scenario: str,
    warn_threshold: float,
    danger_threshold: float,
) -> dict:
    scored: list[tuple[dict, float, str]] = []
    tension_kn = _DEFAULT_TENSION_BY_SCENARIO[scenario]
    for example in examples:
        result = _score_example(example["features"], tension_kn)
        scored.append((example, result["riskScore"], result["riskLevel"]))

    if scenario == "normal":
        eligible = [item for item in scored if item[0].get("damageType") == 0 and item[2] == "NORMAL"]
        if eligible:
            return min(eligible, key=lambda item: item[1])[0]
        eligible = [item for item in scored if item[0].get("damageType") == 0]
        return min(eligible, key=lambda item: item[1])[0]

    if scenario == "danger":
        eligible = [item for item in scored if item[0].get("damageType") == 2 and item[2] == "DANGER"]
        if eligible:
            return max(eligible, key=lambda item: item[1])[0]
        eligible = [item for item in scored if item[0].get("damageType") == 2]
        return max(eligible, key=lambda item: item[1])[0]

    target = (warn_threshold + danger_threshold) / 2.0
    eligible = [item for item in scored if item[2] == "CAUTION"]
    if eligible:
        return min(eligible, key=lambda item: abs(item[1] - target))[0]
    return min(scored, key=lambda item: abs(item[1] - target))[0]


def _fallback_profiles() -> dict[str, dict[str, Any]]:
    return {
        "normal": {
            "scenario": "normal",
            "exampleId": "fallback-normal",
            "sourceDamageType": 0,
            "expectedRiskLevel": "NORMAL",
            "expectedRiskScore": 0.1,
            "features": {
                "rms": 0.05,
                "peakAmplitude": 45.0,
                "energy": 2.5,
                "dominantFrequencyHz": 180.0,
                "riseTimeMs": 1.2,
                "durationMs": 1.8,
            },
            "context": {
                "materialType": "synthetic-rope-proxy",
                "tensionEstimateKn": 70.0,
                "temperatureC": 25.0,
                "humidityPct": 55.0,
            },
        },
        "caution": {
            "scenario": "caution",
            "exampleId": "fallback-caution",
            "sourceDamageType": 0,
            "expectedRiskLevel": "CAUTION",
            "expectedRiskScore": 0.28,
            "features": {
                "rms": 0.28,
                "peakAmplitude": 61.0,
                "energy": 5.5,
                "dominantFrequencyHz": 290.0,
                "riseTimeMs": 1.1,
                "durationMs": 2.9,
            },
            "context": {
                "materialType": "synthetic-rope-proxy",
                "tensionEstimateKn": 140.0,
                "temperatureC": 27.0,
                "humidityPct": 58.0,
            },
        },
        "danger": {
            "scenario": "danger",
            "exampleId": "fallback-danger",
            "sourceDamageType": 2,
            "expectedRiskLevel": "DANGER",
            "expectedRiskScore": 0.42,
            "features": {
                "rms": 0.62,
                "peakAmplitude": 82.0,
                "energy": 8.8,
                "dominantFrequencyHz": 440.0,
                "riseTimeMs": 1.7,
                "durationMs": 3.8,
            },
            "context": {
                "materialType": "synthetic-rope-proxy",
                "tensionEstimateKn": 220.0,
                "temperatureC": 28.0,
                "humidityPct": 52.0,
            },
        },
    }


def build_demo_catalog() -> dict[str, dict[str, Any]]:
    artifact = _load_local_artifact()
    if artifact is None:
        return _fallback_profiles()
    requested_variant = os.environ.get("LOCAL_ML_MODEL_VARIANT", "").strip()
    default_variant = ((artifact.get("runtime") or {}).get("defaultVariant")) or "hybrid"
    stored_profiles = artifact.get("demoProfiles")
    if (
        isinstance(stored_profiles, dict)
        and {"normal", "caution", "danger"} <= set(stored_profiles.keys())
        and (not requested_variant or requested_variant == default_variant)
    ):
        return stored_profiles

    examples = _core_examples(artifact)
    if not examples:
        return _fallback_profiles()

    policy = artifact.get("policy") or {}
    warn_threshold = float(policy.get("warnThreshold", 0.35))
    danger_threshold = float(policy.get("dangerThreshold", 0.70))
    stats = _feature_stats(examples)

    selected = {
        "normal": _select_best_example(examples, "normal", warn_threshold, danger_threshold),
        "caution": _select_best_example(examples, "caution", warn_threshold, danger_threshold),
        "danger": _select_best_example(examples, "danger", warn_threshold, danger_threshold),
    }
    return {
        scenario: _profile_from_example(example, scenario, stats)
        for scenario, example in selected.items()
    }
