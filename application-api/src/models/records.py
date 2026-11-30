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

WORKFLOW_NEW = "NEW"
WORKFLOW_ACKNOWLEDGED = "ACKNOWLEDGED"
WORKFLOW_IN_PROGRESS = "IN_PROGRESS"
WORKFLOW_RESOLVED = "RESOLVED"
WORKFLOW_FALSE_POSITIVE = "FALSE_POSITIVE"
WORKFLOW_STATUSES = (
    WORKFLOW_NEW,
    WORKFLOW_ACKNOWLEDGED,
    WORKFLOW_IN_PROGRESS,
    WORKFLOW_RESOLVED,
    WORKFLOW_FALSE_POSITIVE,
)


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


# Sensor provisioning modes: a freshly added mooring line is PENDING until the
# operator clamps a physical piezo sensor to that line's eye/splice (DEVICE) or
# explicitly opts into simulated readings (VIRTUAL). One-time onboarding; only
# VIRTUAL→DEVICE may follow when real hardware is installed later.
SENSOR_PENDING = "PENDING"
SENSOR_DEVICE = "DEVICE"
SENSOR_VIRTUAL = "VIRTUAL"
SENSOR_MODES = (SENSOR_PENDING, SENSOR_DEVICE, SENSOR_VIRTUAL)


@dataclass
class BollardRecord:
    """A fixed quay-side bollard used as a mooring geometry/attachment asset.

    Piezo sensors belong to individual ``LineStatus`` records, not bollards.
    ``positionM`` is the bollard's position along the quay in metres from the
    berth's west end, which the digital twin uses for placement.
    """

    bollardId: str
    siteId: str
    berthId: str
    positionM: float
    createdAt: str
    updatedAt: str
    label: Optional[str] = None
    twinSlot: Optional[int] = None  # bound digital-twin post number (1-based)
    source: Optional[str] = None  # "PORT_MIS": created by the Port-MIS mooring sync

    def to_dict(self) -> dict:
        return _clean(asdict(self))


# Load-cell channels of one IoT Thing: sensorId "<thingName>#<channel>" (e.g. factorypulse_gateway_01#1).
TENSION_SENSOR_SEP = "#"


def tension_sensor_id(device_id: str, channel: int) -> str:
    return f"{device_id}{TENSION_SENSOR_SEP}{channel}"


def is_tension_sensor_id(sensor_id: Optional[str]) -> bool:
    return bool(sensor_id) and TENSION_SENSOR_SEP in sensor_id


@dataclass
class LineStatus:
    """Latest state of one individually instrumented mooring line.

    A physical piezo sensor is clamped to this line's eye/splice near its ship
    connection point, so ``sensorId`` is permanently owned by ``lineId``.
    ``bollardId`` only describes the current quay attachment geometry and
    ``vesselId`` is the active berthing-session association.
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
    deviceOnline: bool = False
    lastSeenAt: Optional[str] = None  # last lifecycle/heartbeat/measurement receipt
    lastMeasurementAt: Optional[str] = None  # device timestamp of last accepted non-idle value
    statusMeasurementAt: Optional[str] = None  # device timestamp of the measurement that set riskLevel
    sensorMode: str = SENSOR_PENDING
    sensorId: Optional[str] = None  # AWS IoT Thing id attached to this line
    sensorBoundAt: Optional[str] = None
    bollardId: Optional[str] = None  # current quay attachment point
    vesselId: Optional[str] = None  # transient: vessel moored on this line right now
    # Latest load-cell threshold frame (services.tension_ingest). Kept apart from
    # the AI riskLevel; round-tripped so put_item does not drop it.
    tension: Optional[dict] = None

    @property
    def provisioned(self) -> bool:
        # A gateway-mapped load cell (tension) is a physical sensor too, so the
        # Port-MIS sync must not auto-remove its line on a departure report.
        return self.sensorMode != SENSOR_PENDING or bool(self.tension)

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
                "lastSeenAt": self.lastSeenAt,
                "lastMeasurementAt": self.lastMeasurementAt,
                "statusMeasurementAt": self.statusMeasurementAt,
                "sensorMode": self.sensorMode,
                "sensorId": self.sensorId,
                "sensorBoundAt": self.sensorBoundAt,
                "bollardId": self.bollardId,
                "vesselId": self.vesselId,
                "tension": self.tension,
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
    responseGuidance: Optional[dict] = None
    acknowledged: bool = False
    acknowledgedAt: Optional[str] = None
    workflowStatus: str = WORKFLOW_NEW
    workflowUpdatedAt: Optional[str] = None
    workflowNote: Optional[str] = None
    handledBy: Optional[str] = None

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
                "responseGuidance": self.responseGuidance,
                "acknowledged": self.acknowledged,
                "acknowledgedAt": self.acknowledgedAt,
                "workflowStatus": self.workflowStatus,
                "workflowUpdatedAt": self.workflowUpdatedAt,
                "workflowNote": self.workflowNote,
                "handledBy": self.handledBy,
            }
        )


@dataclass
class AlertRecord:
    alertId: str
    eventId: str
    lineId: str
    riskLevel: str
    message: str
    channel: str  # SNS_EMAIL+SMS | TEST
    sentAt: str
    traceId: str
    messageId: Optional[str] = None
    smsRecipientCount: int = 0

    def to_dict(self) -> dict:
        return _clean(asdict(self))


@dataclass
class SmsRecipientRecord:
    recipientId: str
    name: str
    phoneNumber: str
    createdAt: str
    updatedAt: str
    siteId: Optional[str] = None
    berthId: Optional[str] = None
    role: Optional[str] = None
    enabled: bool = True
    smsOptIn: bool = True
    notes: Optional[str] = None
    lastNotifiedAt: Optional[str] = None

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
    # Port-MIS reference when registered from a real 입출항 신고 (dedupes the twin's real-only list).
    callSign: Optional[str] = None
    nationality: Optional[str] = None
    grossTonnage: Optional[float] = None
    portCallArrivedAt: Optional[str] = None
    # "PORT_MIS": registered automatically by the Port-MIS mooring sync (sensorless lines).
    source: Optional[str] = None
    # Set by the sync when Port-MIS reports a departure but the vessel needs an operator departure.
    portMisDepartedAt: Optional[str] = None

    def to_dict(self) -> dict:
        return _clean(asdict(self))
