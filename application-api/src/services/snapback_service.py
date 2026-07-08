"""Deterministic snap-back physics.

Computes a dead-zone radius and polygon when a line is judged DANGER. This is a
PoC-grade model: radius grows with stored elastic energy (approximated from
tension) and risk confidence. The polygon is a directional cone centred on the
line anchor, pointing along the rope's snap-back heading.

Bedrock is intentionally NOT involved here - all coordinates are deterministic.
"""
from __future__ import annotations

import math

from models.records import LineStatus, Point, SnapbackZone

# Tunables (PoC). RADIUS_K is calibrated so tension ~145kN at high risk yields
# a radius close to the documented example (~18.4 m).
RADIUS_K = 1.55
MAX_RADIUS_M = 40.0
CONE_SPAN_DEG = 70.0
CONE_STEPS = 4


def compute_zone(line: LineStatus, tension_kn: float, risk_score: float) -> SnapbackZone:
    """Return the snap-back dead zone for a DANGER line."""
    tension_kn = max(0.0, float(tension_kn))
    risk_score = max(0.0, min(1.0, float(risk_score)))

    # Energy proxy ~ sqrt(tension); scale mildly by risk confidence.
    radius = RADIUS_K * math.sqrt(tension_kn) * (0.7 + 0.3 * risk_score)
    radius = round(min(radius, MAX_RADIUS_M), 1)

    polygon = _cone_polygon(
        line.layout.anchorX,
        line.layout.anchorY,
        line.layout.headingDeg,
        radius,
    )
    return SnapbackZone(radiusMeters=radius, polygon=polygon)


def _cone_polygon(cx: float, cy: float, heading_deg: float, radius: float):
    """Build a sector/cone polygon: apex at (cx, cy) + an arc of radius points."""
    points = [Point(x=round(cx, 1), y=round(cy, 1))]
    start = heading_deg - CONE_SPAN_DEG / 2.0
    for i in range(CONE_STEPS + 1):
        angle = math.radians(start + CONE_SPAN_DEG * i / CONE_STEPS)
        points.append(
            Point(
                x=round(cx + radius * math.cos(angle), 1),
                y=round(cy + radius * math.sin(angle), 1),
            )
        )
    return points
