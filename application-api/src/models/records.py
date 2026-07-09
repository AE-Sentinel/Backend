"""Persisted domain records (DynamoDB items) and shared value objects.

All field names are camelCase and enum values are uppercase, per the interface
contract. ``to_dict`` produces JSON/API-ready dictionaries.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import List, Optional

# Shared risk enum (must not be changed in a single repo - see contracts docs).
NORMAL = "NORMAL"
CAUTION = "CAUTION"
DANGER = "DANGER"
RISK_LEVELS = (NORMAL, CAUTION, DANGER)


def _clean(d: dict) -> dict:
    """Drop keys whose value is None so payloads stay compact."""
    return {k: v for k, v in d.items() if v is not None}


@dataclass
class Point:
    x: float
    y: float


@dataclass
class SnapbackZone:
    radiusMeters: float
    polygon: List[Point]

    def to_dict(self) -> dict:
        return {
            "radiusMeters": self.radiusMeters,
            "polygon": [asdict(p) for p in self.polygon],
        }


@dataclass
class LineLayout:
    """Berth-plan geometry of a mooring line, used by the physics engine.

    ``anchorX/anchorY`` is the load point on the berth plan (pixel/meter grid)
    and ``headingDeg`` is the direction the rope would snap back toward.
    """

    anchorX: float
    anchorY: float
    headingDeg: float


# Sensor provisioning modes: a freshly added bollard is PENDING until the
# operator either pairs a physical AE sensor (DEVICE) or opts into simulated
# readings (VIRTUAL). One-time onboarding; only VIRTUAL→DEVICE may follow
# (installing real hardware later).
SENSOR_PENDING = "PENDING"
SENSOR_DEVICE = "DEVICE"
SENSOR_VIRTUAL = "VIRTUAL"
SENSOR_MODES = (SENSOR_PENDING, SENSOR_DEVICE, SENSOR_VIRTUAL)


@dataclass
class BollardRecord:
    """A fixed quay-side bollard carrying an AE sensor (shore asset).

    Sensors are installed once on shore bollards owned by the port operator —
    never on visiting vessels (see docs/sensor-placement-decision.md).
    ``positionM`` is the bollard's position along the quay in metres from the
    berth's west end, which the digital twin uses for placement.

    ``sensorMode`` is the one-time onboarding state (PENDING → DEVICE|VIRTUAL);
    mooring lines may only attach to a provisioned (non-PENDING) bollard.
    """

    bollardId: str
    siteId: str
    berthId: str
    positionM: float
    createdAt: str
    updatedAt: str
    label: Optional[str] = None
    twinSlot: Optional[int] = None  # bound digital-twin post number (1-based)
    sensorMode: str = SENSOR_PENDING
    sensorId: Optional[str] = None  # physical AE sensor id (DEVICE mode)
    sensorBoundAt: Optional[str] = None

    @property
    def provisioned(self) -> bool:
        return self.sensorMode != SENSOR_PENDING

    def to_dict(self) -> dict:
        return _clean(asdict(self))


@dataclass
class LineStatus:
    """Latest state of one mooring line as seen by its shore-bollard sensor.

    ``bollardId`` is the sensor's permanent home (fixed shore asset).
    ``vesselId`` is a berthing-session association only: it is set when a
    vessel berths and the line is made fast, and cleared again on departure.
    """

    lineId: str
    siteId: str
    berthId: str
    riskLevel: str
    riskScore: float
    updatedAt: str
    layout: LineLayout
    lastEventId: Optional[str] = None
    snapbackZone: Optional[SnapbackZone] = None
    deviceOnline: bool = True
    bollardId: Optional[str] = None  # permanent home bollard of this sensor
    vesselId: Optional[str] = None  # transient: vessel moored on this line right now

    def to_dict(self) -> dict:
        return _clean(
            {
                "lineId": self.lineId,
                "siteId": self.siteId,
                "berthId": self.berthId,
                "riskLevel": self.riskLevel,
                "riskScore": self.riskScore,
                "updatedAt": self.updatedAt,
                "layout": asdict(self.layout),
                "lastEventId": self.lastEventId,
                "snapbackZone": self.snapbackZone.to_dict() if self.snapbackZone else None,
                "deviceOnline": self.deviceOnline,
                "bollardId": self.bollardId,
                "vesselId": self.vesselId,
            }
        )


@dataclass
class EventRecord:
    eventId: str
    traceId: str
    lineId: str
    siteId: str
    berthId: str
    riskLevel: str
    riskScore: float
    classProbabilities: dict
    modelVersion: str
    occurredAt: str
    createdAt: str
    features: dict = field(default_factory=dict)
    context: dict = field(default_factory=dict)
    snapbackZone: Optional[SnapbackZone] = None
    alertMessage: Optional[str] = None
    acknowledged: bool = False
    acknowledgedAt: Optional[str] = None

    def to_dict(self) -> dict:
        return _clean(
            {
                "eventId": self.eventId,
                "traceId": self.traceId,
                "lineId": self.lineId,
                "siteId": self.siteId,
                "berthId": self.berthId,
                "riskLevel": self.riskLevel,
                "riskScore": self.riskScore,
                "classProbabilities": self.classProbabilities,
                "modelVersion": self.modelVersion,
                "occurredAt": self.occurredAt,
                "createdAt": self.createdAt,
                "features": self.features,
                "context": self.context,
                "snapbackZone": self.snapbackZone.to_dict() if self.snapbackZone else None,
                "alertMessage": self.alertMessage,
                "acknowledged": self.acknowledged,
                "acknowledgedAt": self.acknowledgedAt,
            }
        )


@dataclass
class AlertRecord:
    alertId: str
    eventId: str
    lineId: str
    riskLevel: str
    message: str
    channel: str  # SNS | TEST
    sentAt: str
    traceId: str
    messageId: Optional[str] = None

    def to_dict(self) -> dict:
        return _clean(asdict(self))


VESSEL_STATUSES = ("BERTHED", "APPROACHING", "DEPARTED")


@dataclass
class VesselRecord:
    """A visiting ship. Carries no sensor hardware of its own.

    Sensors live on shore bollards; while the vessel is berthed its mooring
    lines reference it via the transient ``LineStatus.vesselId`` association
    (set by the berthing workflow, cleared on departure). ``lat``/``lon``
    place the vessel marker on the map.
    """

    vesselId: str
    name: str
    siteId: str
    berthId: str
    createdAt: str
    updatedAt: str
    imo: Optional[str] = None
    vesselType: Optional[str] = None
    lengthOverallM: Optional[float] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    status: str = "BERTHED"

    def to_dict(self) -> dict:
        return _clean(asdict(self))
