"""Application repository.

Stores mooring-line latest status, event history, alert history and WebSocket
connection ids. Two interchangeable backends implement the same interface:

- ``InMemoryAppRepository`` (default): keeps state in process. Ideal for local
  runs, the publisher-simulator and the 2-week PoC. Seeds a few demo lines so
  the REST endpoints return data before any IoT event arrives.
- ``DynamoAppRepository``: used automatically when ``LINES_TABLE`` /
  ``EVENTS_TABLE`` env vars are set.

``get_repository()`` returns a process-wide singleton (persists across warm
Lambda invocations).
"""
from __future__ import annotations

from typing import List, Optional

from common import config
from common.errors import AppError, EVENT_NOT_FOUND
from common.ids import utcnow_iso
from models import records
from models.records import (
    AlertRecord,
    BollardRecord,
    EventRecord,
    LineLayout,
    LineStatus,
    SmsRecipientRecord,
    VesselRecord,
)


# --- Demo seed data (in-memory backend only) ---------------------------------
def _seed_vessels() -> List[VesselRecord]:
    now = utcnow_iso()
    return [
        VesselRecord(
            vesselId="vessel-01", name="HYUNDAI FORWARD", siteId="yard-a", berthId="berth-01",
            createdAt=now, updatedAt=now, imo="9812345", vesselType="Container",
            lengthOverallM=300.0, lat=34.7517, lon=126.3894, status="BERTHED",
        ),
        VesselRecord(
            vesselId="vessel-02", name="SEA GUARDIAN", siteId="yard-a", berthId="berth-02",
            createdAt=now, updatedAt=now, imo="9765432", vesselType="Bulk Carrier",
            lengthOverallM=229.0, lat=34.7531, lon=126.3925, status="BERTHED",
        ),
    ]


def _seed_bollards() -> List[BollardRecord]:
    """Fixed shore attachment points — every 20 m along each berth."""
    now = utcnow_iso()
    out: List[BollardRecord] = []
    n = 1
    for berth_id in ("berth-01", "berth-02"):
        for k in range(6):
            out.append(
                BollardRecord(
                    bollardId=f"bollard-{n:02d}",
                    siteId="yard-a",
                    berthId=berth_id,
                    positionM=float(k * 20),
                    createdAt=now,
                    updatedAt=now,
                    label=f"B-{n:02d}",
                )
            )
            n += 1
    return out


def _seed_lines() -> List[LineStatus]:
    now = utcnow_iso()
    # (lineId, quay bollard, berth, moored vessel, sensor mode/id, layout)
    specs = [
        ("mooring-01", "bollard-01", "berth-01", "vessel-01", records.SENSOR_DEVICE, "ae-0001", LineLayout(120.0, 80.0, 200.0)),
        ("mooring-02", "bollard-04", "berth-01", "vessel-01", records.SENSOR_DEVICE, "ae-0002", LineLayout(180.0, 90.0, 160.0)),
        ("mooring-03", "bollard-08", "berth-02", "vessel-02", records.SENSOR_VIRTUAL, None, LineLayout(150.0, 110.0, 130.0)),
    ]
    return [
        LineStatus(
            lineId=line_id,
            siteId="yard-a",
            berthId=berth_id,
            riskLevel=records.NORMAL,
            riskScore=0.0,
            updatedAt=now,
            layout=layout,
            deviceOnline=mode == records.SENSOR_VIRTUAL,
            sensorMode=mode,
            sensorId=sensor_id,
            sensorBoundAt=now if mode != records.SENSOR_PENDING else None,
            bollardId=bollard_id,
            vesselId=vessel_id,
        )
        for line_id, bollard_id, berth_id, vessel_id, mode, sensor_id, layout in specs
    ]


def _seed_sms_recipients() -> List[SmsRecipientRecord]:
    now = utcnow_iso()
    return [
        SmsRecipientRecord(
            recipientId="sms-recipient-01",
            name="현장 안전관리자",
            phoneNumber="+821012345678",
            siteId="yard-a",
            role="Safety",
            createdAt=now,
            updatedAt=now,
            notes="로컬 데모용 번호입니다. 실제 배포 전 운영 번호로 교체하세요.",
        )
    ]


class InMemoryAppRepository:
    """Process-local repository backend."""

    def __init__(self, seed: bool = True):
        self._lines: dict[str, LineStatus] = {}
        self._events: dict[str, EventRecord] = {}
        self._alerts: dict[str, AlertRecord] = {}
        self._sms_recipients: dict[str, SmsRecipientRecord] = {}
        self._settings: dict[str, dict] = {}
        self._tension_alerts: dict[str, str] = {}  # lineId -> last tension alert time
        self._connections: set[str] = set()
        self._seen_events: set[str] = set()
        self._vessels: dict[str, VesselRecord] = {}
        self._bollards: dict[str, BollardRecord] = {}
        if seed:
            for vessel in _seed_vessels():
                self._vessels[vessel.vesselId] = vessel
            for bollard in _seed_bollards():
                self._bollards[bollard.bollardId] = bollard
            for line in _seed_lines():
                self._lines[line.lineId] = line
            for recipient in _seed_sms_recipients():
                self._sms_recipients[recipient.recipientId] = recipient

    # --- idempotency ---
    def is_duplicate(self, event_id: str) -> bool:
        return event_id in self._seen_events

    def mark_seen(self, event_id: str) -> None:
        self._seen_events.add(event_id)

    # --- lines ---
    def upsert_line_status(self, line: LineStatus) -> None:
        self._lines[line.lineId] = line

    def accept_line_measurement(
        self,
        line_id: str,
        occurred_at: str,
        received_at: str,
    ) -> Optional[LineStatus]:
        """Atomically claim the newest device measurement for a line.

        Lambda invocations may finish out of order. Only a strictly newer
        device timestamp may advance ``lastMeasurementAt``; callers must skip
        inference when this returns ``None``.
        """
        line = self.get_line(line_id)
        if line is None:
            return None
        if line.lastMeasurementAt and occurred_at <= line.lastMeasurementAt:
            return None
        line.deviceOnline = True
        line.lastSeenAt = received_at
        line.lastMeasurementAt = occurred_at
        line.updatedAt = received_at
        self.upsert_line_status(line)
        return line

    def apply_line_inference_if_current(
        self,
        line_id: str,
        measurement_at: str,
        *,
        risk_level: str,
        risk_score: float,
        event_id: str,
        snapback_zone,
        updated_at: str,
    ) -> bool:
        """Apply a model result unless a newer measurement's result owns the status.

        Status advances monotonically by measurement time. Under a continuous
        stream (readings every 1-2s, inference 1.5s+) a result usually lands
        after newer raw readings arrived; it must still update the status —
        only a result OLDER than the one currently shown may be dropped.
        """
        line = self.get_line(line_id)
        if line is None:
            return False
        prev = line.statusMeasurementAt
        if prev is not None and measurement_at <= prev:
            return False
        line.statusMeasurementAt = measurement_at
        line.riskLevel = risk_level
        line.riskScore = risk_score
        line.lastEventId = event_id
        line.snapbackZone = snapback_zone
        line.updatedAt = updated_at
        self.upsert_line_status(line)
        return True

    def clear_line_tension(self, line_id: str) -> None:
        line = self.get_line(line_id)
        if line is not None and line.tension is not None:
            line.tension = None
            line.updatedAt = utcnow_iso()

    def apply_line_tension(self, line_id: str, tension: dict) -> str:
        """Store a tension frame only if strictly newer (by gateway ``observedAt``).

        Returns (``APPLIED`` | ``STALE`` | ``NO_LINE``, replaced frame or None).
        """
        line = self.get_line(line_id)
        if line is None:
            return "NO_LINE", None
        if line.tension and tension["observedAt"] <= line.tension.get("observedAt", ""):
            return "STALE", None
        previous, line.tension = line.tension, tension
        line.lastSeenAt = tension.get("receivedAt")
        line.deviceOnline = line.sensorMode == records.SENSOR_DEVICE
        return "APPLIED", previous

    def claim_tension_alert(self, line_id: str, now_iso: str, cutoff_iso: str) -> bool:
        last = self._tension_alerts.get(line_id)
        if last is not None and last >= cutoff_iso:
            return False
        self._tension_alerts[line_id] = now_iso
        return True

    def apply_line_idle_status(
        self, line_id: str, measurement_at: str, updated_at: str
    ) -> Optional[str]:
        """Idle-band reading: monotonically return the shown status to NORMAL."""
        line = self.get_line(line_id)
        if line is None:
            return None
        prev = line.statusMeasurementAt
        if prev is not None and measurement_at <= prev:
            return None
        previous_level = line.riskLevel
        line.statusMeasurementAt = measurement_at
        line.riskLevel = records.NORMAL
        line.riskScore = 0.0
        line.snapbackZone = None
        line.updatedAt = updated_at
        self.upsert_line_status(line)
        return previous_level

    def get_line(self, line_id: str) -> Optional[LineStatus]:
        return self._lines.get(line_id)

    def list_lines(self) -> List[LineStatus]:
        return sorted(self._lines.values(), key=lambda l: l.lineId)

    def get_line_by_sensor_id(self, sensor_id: str) -> Optional[LineStatus]:
        """Resolve the administrator-owned sensor assignment.

        IoT devices never carry line/site/berth ids.  The current Lines table
        mapping is authoritative, so reassignment requires no firmware change.
        DynamoAppRepository inherits this method and dispatches list_lines() to
        its persisted table implementation.
        """
        wanted = (sensor_id or "").strip().lower()
        if not wanted:
            return None
        return next(
            (
                line
                for line in self.list_lines()
                if line.sensorMode == records.SENSOR_DEVICE
                and line.sensorId
                and line.sensorId.strip().lower() == wanted
            ),
            None,
        )

    def ensure_line(self, line_id: str, site_id: str, berth_id: str) -> LineStatus:
        line = self._lines.get(line_id)
        if line is None:
            # Derive a stable pseudo-layout from the id so the physics engine
            # always has an anchor even for lines we have not seen before.
            h = abs(hash(line_id))
            line = LineStatus(
                lineId=line_id,
                siteId=site_id,
                berthId=berth_id,
                riskLevel=records.NORMAL,
                riskScore=0.0,
                updatedAt=utcnow_iso(),
                layout=LineLayout(
                    anchorX=float(100 + h % 100),
                    anchorY=float(80 + h % 60),
                    headingDeg=float(h % 360),
                ),
            )
            self._lines[line_id] = line
        return line

    def delete_line(self, line_id: str) -> bool:
        return self._lines.pop(line_id, None) is not None

    # --- vessels ---
    def put_vessel(self, vessel: VesselRecord) -> None:
        self._vessels[vessel.vesselId] = vessel

    def get_vessel(self, vessel_id: str) -> Optional[VesselRecord]:
        return self._vessels.get(vessel_id)

    def list_vessels(self) -> List[VesselRecord]:
        return sorted(self._vessels.values(), key=lambda v: v.vesselId)

    def delete_vessel(self, vessel_id: str) -> bool:
        return self._vessels.pop(vessel_id, None) is not None

    # --- bollards (fixed shore assets) ---
    def put_bollard(self, bollard: BollardRecord) -> None:
        self._bollards[bollard.bollardId] = bollard

    def get_bollard(self, bollard_id: str) -> Optional[BollardRecord]:
        return self._bollards.get(bollard_id)

    def list_bollards(self) -> List[BollardRecord]:
        return sorted(self._bollards.values(), key=lambda b: (b.berthId, b.positionM))

    def delete_bollard(self, bollard_id: str) -> bool:
        return self._bollards.pop(bollard_id, None) is not None

    # --- events ---
    def put_event(self, event: EventRecord) -> None:
        self._events[event.eventId] = event

    def get_event(self, event_id: str) -> Optional[EventRecord]:
        return self._events.get(event_id)

    def list_events(
        self,
        line_id: Optional[str] = None,
        risk_level: Optional[str] = None,
        limit: int = 50,
    ) -> List[EventRecord]:
        items = list(self._events.values())
        if line_id:
            items = [e for e in items if e.lineId == line_id]
        if risk_level == "ABNORMAL":
            items = [e for e in items if e.riskLevel in (records.CAUTION, records.DANGER)]
        elif risk_level:
            items = [e for e in items if e.riskLevel == risk_level]
        items.sort(key=lambda e: e.createdAt, reverse=True)
        return items[:limit]

    def ack_event(self, event_id: str) -> EventRecord:
        event = self._events.get(event_id)
        if event is None:
            raise AppError(EVENT_NOT_FOUND, f"eventId {event_id} was not found", 404)
        event.acknowledged = True
        event.acknowledgedAt = utcnow_iso()
        event.workflowStatus = records.WORKFLOW_ACKNOWLEDGED
        event.workflowUpdatedAt = event.acknowledgedAt
        return event

    def delete_event(self, event_id: str) -> bool:
        return self._events.pop(event_id, None) is not None

    # --- alerts ---
    def put_alert(self, alert: AlertRecord) -> None:
        self._alerts[alert.alertId] = alert

    def has_alert_for_event(self, event_id: str) -> bool:
        return any(a.eventId == event_id for a in self._alerts.values())

    def list_alerts(self, limit: int = 50) -> List[AlertRecord]:
        items = sorted(self._alerts.values(), key=lambda a: a.sentAt, reverse=True)
        return items[:limit]

    def get_alert(self, alert_id: str) -> Optional[AlertRecord]:
        return self._alerts.get(alert_id)

    def delete_alert(self, alert_id: str) -> bool:
        return self._alerts.pop(alert_id, None) is not None

    # --- operator settings ---
    def get_setting(self, setting_id: str) -> Optional[dict]:
        value = self._settings.get(setting_id)
        return dict(value) if value is not None else None

    def put_setting(self, setting_id: str, value: dict) -> None:
        self._settings[setting_id] = dict(value)

    # --- SMS recipients ---
    def put_sms_recipient(self, recipient: SmsRecipientRecord) -> None:
        self._sms_recipients[recipient.recipientId] = recipient

    def get_sms_recipient(self, recipient_id: str) -> Optional[SmsRecipientRecord]:
        return self._sms_recipients.get(recipient_id)

    def list_sms_recipients(self) -> List[SmsRecipientRecord]:
        return sorted(
            self._sms_recipients.values(),
            key=lambda r: (r.siteId or "", r.berthId or "", r.name, r.recipientId),
        )

    def delete_sms_recipient(self, recipient_id: str) -> bool:
        return self._sms_recipients.pop(recipient_id, None) is not None

    # --- websocket connections ---
    def add_connection(self, connection_id: str) -> None:
        self._connections.add(connection_id)

    def remove_connection(self, connection_id: str) -> None:
        self._connections.discard(connection_id)

    def list_connections(self) -> List[str]:
        return list(self._connections)

    # --- dashboard ---
    def summary(self) -> dict:
        lines = self.list_lines()
        counts = {records.NORMAL: 0, records.CAUTION: 0, records.DANGER: 0}
        for line in lines:
            counts[line.riskLevel] = counts.get(line.riskLevel, 0) + 1
        unacked = [
            e for e in self._events.values()
            if e.riskLevel == records.DANGER
            and e.workflowStatus not in (records.WORKFLOW_RESOLVED, records.WORKFLOW_FALSE_POSITIVE)
        ]
        return {
            "totalLines": len(lines),
            "riskCounts": counts,
            "activeDangerEvents": len(unacked),
            "totalEvents": len(self._events),
            "totalAlerts": len(self._alerts),
            "totalSmsRecipients": len(self._sms_recipients),
            "totalVessels": len(self._vessels),
            "totalBollards": len(self._bollards),
            "generatedAt": utcnow_iso(),
        }


class DynamoAppRepository(InMemoryAppRepository):
    """DynamoDB-backed repository.

    Overrides the durable line/event/alert operations to read and write
    DynamoDB tables. Dedup relies on the event row itself being the marker.

    WebSocket connection ids are persisted in ``CONNECTIONS_TABLE`` when it is
    configured, so that connections registered by the WebSocket Lambda are
    visible to the ingestion/orchestrator Lambda broadcasting risk updates. If
    ``CONNECTIONS_TABLE`` is not set, connections fall back to the in-memory set
    (single-process only).
    """

    def __init__(self):
        super().__init__(seed=False)
        import boto3

        ddb = boto3.resource("dynamodb", region_name=config.AWS_REGION)
        self._lines_tbl = ddb.Table(config.LINES_TABLE)
        self._events_tbl = ddb.Table(config.EVENTS_TABLE)
        self._alerts_tbl = ddb.Table(config.ALERTS_TABLE) if config.ALERTS_TABLE else None
        self._vessels_tbl = ddb.Table(config.VESSELS_TABLE) if config.VESSELS_TABLE else None
        self._bollards_tbl = ddb.Table(config.BOLLARDS_TABLE) if config.BOLLARDS_TABLE else None
        self._sms_recipients_tbl = (
            ddb.Table(config.SMS_RECIPIENTS_TABLE) if config.SMS_RECIPIENTS_TABLE else None
        )
        self._settings_tbl = (
            ddb.Table(config.SETTINGS_TABLE) if config.SETTINGS_TABLE else None
        )
        self._connections_tbl = (
            ddb.Table(config.CONNECTIONS_TABLE) if config.CONNECTIONS_TABLE else None
        )

    @staticmethod
    def _to_item(d: dict) -> dict:
        import json
        from decimal import Decimal

        return json.loads(json.dumps(d), parse_float=Decimal)

    @staticmethod
    def _from_item(d: dict):
        import json
        from decimal import Decimal

        def default(o):
            if isinstance(o, Decimal):
                return float(o)
            raise TypeError
        return json.loads(json.dumps(d, default=default))

    @staticmethod
    def _scan_all(table) -> list[dict]:
        """Read every DynamoDB scan page before filtering/sorting in memory."""
        items: list[dict] = []
        kwargs: dict = {}
        while True:
            response = table.scan(**kwargs)
            items.extend(response.get("Items", []))
            key = response.get("LastEvaluatedKey")
            if not key:
                return items
            kwargs["ExclusiveStartKey"] = key

    def is_duplicate(self, event_id: str) -> bool:
        return self.get_event(event_id) is not None

    def mark_seen(self, event_id: str) -> None:  # event row is the marker
        return None

    def upsert_line_status(self, line: LineStatus) -> None:
        self._lines_tbl.put_item(Item=self._to_item(line.to_dict()))

    def accept_line_measurement(
        self,
        line_id: str,
        occurred_at: str,
        received_at: str,
    ) -> Optional[LineStatus]:
        """DynamoDB conditional update preventing concurrent value rollback."""
        from botocore.exceptions import ClientError

        try:
            response = self._lines_tbl.update_item(
                Key={"lineId": line_id},
                UpdateExpression=(
                    "SET deviceOnline = :online, lastSeenAt = :received, "
                    "lastMeasurementAt = :occurred, updatedAt = :received"
                ),
                ConditionExpression=(
                    "attribute_exists(lineId) AND "
                    "(attribute_not_exists(lastMeasurementAt) OR lastMeasurementAt < :occurred)"
                ),
                ExpressionAttributeValues={
                    ":online": True,
                    ":received": received_at,
                    ":occurred": occurred_at,
                },
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return None
            raise
        return _line_from_dict(self._from_item(response["Attributes"]))

    def apply_line_inference_if_current(
        self,
        line_id: str,
        measurement_at: str,
        *,
        risk_level: str,
        risk_score: float,
        event_id: str,
        snapback_zone,
        updated_at: str,
    ) -> bool:
        """Project inference monotonically: never roll back to an older measurement."""
        from botocore.exceptions import ClientError

        names = {"#riskLevel": "riskLevel"}
        values = self._to_item(
            {
                ":measurement": measurement_at,
                ":riskLevel": risk_level,
                ":riskScore": risk_score,
                ":eventId": event_id,
                ":updatedAt": updated_at,
            }
        )
        update = (
            "SET #riskLevel = :riskLevel, riskScore = :riskScore, "
            "lastEventId = :eventId, updatedAt = :updatedAt, "
            "statusMeasurementAt = :measurement"
        )
        if snapback_zone is None:
            update += " REMOVE snapbackZone"
        else:
            values[":snapbackZone"] = self._to_item(snapback_zone.to_dict())
            update += ", snapbackZone = :snapbackZone"
        try:
            self._lines_tbl.update_item(
                Key={"lineId": line_id},
                UpdateExpression=update,
                ConditionExpression=(
                    "attribute_not_exists(statusMeasurementAt) "
                    "OR statusMeasurementAt < :measurement"
                ),
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def clear_line_tension(self, line_id: str) -> None:
        from botocore.exceptions import ClientError

        try:
            self._lines_tbl.update_item(
                Key={"lineId": line_id},
                UpdateExpression="REMOVE tension SET updatedAt = :now",
                ConditionExpression="attribute_exists(lineId)",
                ExpressionAttributeValues={":now": utcnow_iso()},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise

    def apply_line_tension(self, line_id: str, tension: dict) -> str:
        """Conditional write: concurrent Lambda invocations never roll a frame back."""
        from botocore.exceptions import ClientError

        try:
            resp = self._lines_tbl.update_item(
                Key={"lineId": line_id},
                # A frame proves the gateway is alive: same presence fields the piezo path refreshes.
                UpdateExpression="SET tension = :t, lastSeenAt = :seen, deviceOnline = :on",
                ConditionExpression=(
                    "attribute_exists(lineId) AND "
                    "(attribute_not_exists(tension.observedAt) OR tension.observedAt < :o)"
                ),
                ExpressionAttributeValues={
                    ":t": self._to_item(tension),
                    ":o": tension["observedAt"],
                    ":seen": tension.get("receivedAt"),
                    ":on": True,
                },
                ReturnValues="UPDATED_OLD",
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return ("STALE" if exc.response.get("Item") else "NO_LINE"), None
            raise
        old = (resp.get("Attributes") or {}).get("tension")
        return "APPLIED", (self._from_item(old) if old else None)

    def claim_tension_alert(self, line_id: str, now_iso: str, cutoff_iso: str) -> bool:
        """Atomic per-line alert cooldown across concurrent ingest invocations.

        shortcut: tensionAlertAt is not part of LineStatus, so a full put_item of
        the line resets the cooldown; move it into the record if that matters.
        """
        from botocore.exceptions import ClientError

        try:
            self._lines_tbl.update_item(
                Key={"lineId": line_id},
                UpdateExpression="SET tensionAlertAt = :now",
                ConditionExpression=(
                    "attribute_exists(lineId) AND "
                    "(attribute_not_exists(tensionAlertAt) OR tensionAlertAt < :cutoff)"
                ),
                ExpressionAttributeValues={":now": now_iso, ":cutoff": cutoff_iso},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def apply_line_idle_status(
        self, line_id: str, measurement_at: str, updated_at: str
    ) -> Optional[str]:
        """Idle-band reading: monotonically return the shown status to NORMAL.

        Returns the previous riskLevel when applied, ``None`` when a newer
        measurement already owns the status.
        """
        from botocore.exceptions import ClientError

        values = self._to_item(
            {
                ":measurement": measurement_at,
                ":riskLevel": records.NORMAL,
                ":riskScore": 0.0,
                ":updatedAt": updated_at,
            }
        )
        try:
            resp = self._lines_tbl.update_item(
                Key={"lineId": line_id},
                UpdateExpression=(
                    "SET #riskLevel = :riskLevel, riskScore = :riskScore, "
                    "updatedAt = :updatedAt, statusMeasurementAt = :measurement "
                    "REMOVE snapbackZone"
                ),
                ConditionExpression=(
                    "attribute_not_exists(statusMeasurementAt) "
                    "OR statusMeasurementAt < :measurement"
                ),
                ExpressionAttributeNames={"#riskLevel": "riskLevel"},
                ExpressionAttributeValues=values,
                ReturnValues="UPDATED_OLD",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return None
            raise
        old = self._from_item(resp.get("Attributes") or {})
        return str(old.get("riskLevel") or records.NORMAL)

    def get_line(self, line_id: str) -> Optional[LineStatus]:
        resp = self._lines_tbl.get_item(Key={"lineId": line_id})
        item = resp.get("Item")
        return _line_from_dict(self._from_item(item)) if item else None

    def list_lines(self) -> List[LineStatus]:
        items = self._lines_tbl.scan().get("Items", [])
        lines = [_line_from_dict(self._from_item(i)) for i in items]
        return sorted(lines, key=lambda l: l.lineId)

    def ensure_line(self, line_id: str, site_id: str, berth_id: str) -> LineStatus:
        line = self.get_line(line_id)
        if line is None:
            line = super().ensure_line(line_id, site_id, berth_id)
            self.upsert_line_status(line)
        return line

    def delete_line(self, line_id: str) -> bool:
        existed = self.get_line(line_id) is not None
        self._lines_tbl.delete_item(Key={"lineId": line_id})
        return existed

    # --- vessels ---
    def put_vessel(self, vessel: VesselRecord) -> None:
        if self._vessels_tbl is not None:
            self._vessels_tbl.put_item(Item=self._to_item(vessel.to_dict()))

    def get_vessel(self, vessel_id: str) -> Optional[VesselRecord]:
        if self._vessels_tbl is None:
            return None
        resp = self._vessels_tbl.get_item(Key={"vesselId": vessel_id})
        item = resp.get("Item")
        return _vessel_from_dict(self._from_item(item)) if item else None

    def list_vessels(self) -> List[VesselRecord]:
        if self._vessels_tbl is None:
            return []
        items = self._vessels_tbl.scan().get("Items", [])
        vessels = [_vessel_from_dict(self._from_item(i)) for i in items]
        return sorted(vessels, key=lambda v: v.vesselId)

    def delete_vessel(self, vessel_id: str) -> bool:
        if self._vessels_tbl is None:
            return False
        existed = self.get_vessel(vessel_id) is not None
        self._vessels_tbl.delete_item(Key={"vesselId": vessel_id})
        return existed

    # --- bollards ---
    def put_bollard(self, bollard: BollardRecord) -> None:
        if self._bollards_tbl is not None:
            self._bollards_tbl.put_item(Item=self._to_item(bollard.to_dict()))

    def get_bollard(self, bollard_id: str) -> Optional[BollardRecord]:
        if self._bollards_tbl is None:
            return None
        resp = self._bollards_tbl.get_item(Key={"bollardId": bollard_id})
        item = resp.get("Item")
        return _bollard_from_dict(self._from_item(item)) if item else None

    def list_bollards(self) -> List[BollardRecord]:
        if self._bollards_tbl is None:
            return []
        items = self._bollards_tbl.scan().get("Items", [])
        bollards = [_bollard_from_dict(self._from_item(i)) for i in items]
        return sorted(bollards, key=lambda b: (b.berthId, b.positionM))

    def delete_bollard(self, bollard_id: str) -> bool:
        if self._bollards_tbl is None:
            return False
        existed = self.get_bollard(bollard_id) is not None
        self._bollards_tbl.delete_item(Key={"bollardId": bollard_id})
        return existed

    def put_event(self, event: EventRecord) -> None:
        self._events_tbl.put_item(Item=self._to_item(event.to_dict()))

    def get_event(self, event_id: str) -> Optional[EventRecord]:
        resp = self._events_tbl.get_item(Key={"eventId": event_id})
        item = resp.get("Item")
        return _event_from_dict(self._from_item(item)) if item else None

    EVENTS_BY_LINE_INDEX = "lineId-occurredAt-index"

    def _query_line_events(self, line_id: str, risk_level, limit: int) -> List[EventRecord]:
        """Newest-first per-line read via the GSI — the window-assembly hot path."""
        from boto3.dynamodb.conditions import Key

        events: List[EventRecord] = []
        page_limit = limit if not risk_level else max(limit * 5, 100)
        kwargs: dict = {}
        while True:
            resp = self._events_tbl.query(
                IndexName=self.EVENTS_BY_LINE_INDEX,
                KeyConditionExpression=Key("lineId").eq(line_id),
                ScanIndexForward=False,
                Limit=page_limit,
                **kwargs,
            )
            for item in resp.get("Items", []):
                event = _event_from_dict(self._from_item(item))
                if risk_level == "ABNORMAL":
                    if event.riskLevel not in (records.CAUTION, records.DANGER):
                        continue
                elif risk_level and event.riskLevel != risk_level:
                    continue
                events.append(event)
                if len(events) >= limit:
                    return events
            key = resp.get("LastEvaluatedKey")
            if not key:
                return events
            kwargs["ExclusiveStartKey"] = key

    def list_events(self, line_id=None, risk_level=None, limit=50) -> List[EventRecord]:
        if line_id:
            from botocore.exceptions import ClientError

            try:
                return self._query_line_events(line_id, risk_level, limit)
            except ClientError:
                # GSI still creating/backfilling: fall back to the scan path.
                pass
        items = self._scan_all(self._events_tbl)
        events = [_event_from_dict(self._from_item(i)) for i in items]
        if line_id:
            events = [e for e in events if e.lineId == line_id]
        if risk_level == "ABNORMAL":
            events = [e for e in events if e.riskLevel in (records.CAUTION, records.DANGER)]
        elif risk_level:
            events = [e for e in events if e.riskLevel == risk_level]
        events.sort(key=lambda e: e.createdAt, reverse=True)
        return events[:limit]

    def ack_event(self, event_id: str) -> EventRecord:
        event = self.get_event(event_id)
        if event is None:
            raise AppError(EVENT_NOT_FOUND, f"eventId {event_id} was not found", 404)
        event.acknowledged = True
        event.acknowledgedAt = utcnow_iso()
        event.workflowStatus = records.WORKFLOW_ACKNOWLEDGED
        event.workflowUpdatedAt = event.acknowledgedAt
        self.put_event(event)
        return event

    def delete_event(self, event_id: str) -> bool:
        existed = self.get_event(event_id) is not None
        self._events_tbl.delete_item(Key={"eventId": event_id})
        return existed

    def put_alert(self, alert: AlertRecord) -> None:
        if self._alerts_tbl is not None:
            self._alerts_tbl.put_item(Item=self._to_item(alert.to_dict()))

    def has_alert_for_event(self, event_id: str) -> bool:
        if self._alerts_tbl is None:
            return False
        from boto3.dynamodb.conditions import Attr

        resp = self._alerts_tbl.scan(FilterExpression=Attr("eventId").eq(event_id), Limit=1)
        return bool(resp.get("Items"))

    def list_alerts(self, limit: int = 50) -> List[AlertRecord]:
        if self._alerts_tbl is None:
            return []
        items = self._alerts_tbl.scan().get("Items", [])
        alerts = [_alert_from_dict(self._from_item(i)) for i in items]
        alerts.sort(key=lambda a: a.sentAt, reverse=True)
        return alerts[:limit]

    def get_alert(self, alert_id: str) -> Optional[AlertRecord]:
        if self._alerts_tbl is None:
            return None
        resp = self._alerts_tbl.get_item(Key={"alertId": alert_id})
        item = resp.get("Item")
        return _alert_from_dict(self._from_item(item)) if item else None

    def delete_alert(self, alert_id: str) -> bool:
        if self._alerts_tbl is None:
            return False
        existed = self.get_alert(alert_id) is not None
        self._alerts_tbl.delete_item(Key={"alertId": alert_id})
        return existed

    # --- SMS recipients ---
    def get_setting(self, setting_id: str) -> Optional[dict]:
        if self._settings_tbl is None:
            return None
        resp = self._settings_tbl.get_item(Key={"settingId": setting_id})
        item = resp.get("Item")
        if not item:
            return None
        value = self._from_item(item)
        value.pop("settingId", None)
        return value

    def put_setting(self, setting_id: str, value: dict) -> None:
        if self._settings_tbl is not None:
            self._settings_tbl.put_item(Item=self._to_item({"settingId": setting_id, **value}))

    def put_sms_recipient(self, recipient: SmsRecipientRecord) -> None:
        if self._sms_recipients_tbl is not None:
            self._sms_recipients_tbl.put_item(Item=self._to_item(recipient.to_dict()))

    def get_sms_recipient(self, recipient_id: str) -> Optional[SmsRecipientRecord]:
        if self._sms_recipients_tbl is None:
            return None
        resp = self._sms_recipients_tbl.get_item(Key={"recipientId": recipient_id})
        item = resp.get("Item")
        return _sms_recipient_from_dict(self._from_item(item)) if item else None

    def list_sms_recipients(self) -> List[SmsRecipientRecord]:
        if self._sms_recipients_tbl is None:
            return []
        items = self._sms_recipients_tbl.scan().get("Items", [])
        recipients = [_sms_recipient_from_dict(self._from_item(i)) for i in items]
        return sorted(
            recipients,
            key=lambda r: (r.siteId or "", r.berthId or "", r.name, r.recipientId),
        )

    def delete_sms_recipient(self, recipient_id: str) -> bool:
        if self._sms_recipients_tbl is None:
            return False
        existed = self.get_sms_recipient(recipient_id) is not None
        self._sms_recipients_tbl.delete_item(Key={"recipientId": recipient_id})
        return existed

    # --- websocket connections (persisted in DynamoDB) ---
    def add_connection(self, connection_id: str) -> None:
        if self._connections_tbl is None:
            return super().add_connection(connection_id)
        self._connections_tbl.put_item(
            Item={"connectionId": connection_id, "connectedAt": utcnow_iso()}
        )

    def remove_connection(self, connection_id: str) -> None:
        if self._connections_tbl is None:
            return super().remove_connection(connection_id)
        self._connections_tbl.delete_item(Key={"connectionId": connection_id})

    def list_connections(self) -> List[str]:
        if self._connections_tbl is None:
            return super().list_connections()
        connections: List[str] = []
        scan_kwargs = {"ProjectionExpression": "connectionId"}
        while True:
            resp = self._connections_tbl.scan(**scan_kwargs)
            connections.extend(i["connectionId"] for i in resp.get("Items", []))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            scan_kwargs["ExclusiveStartKey"] = last_key
        return connections

    def summary(self) -> dict:
        lines = self.list_lines()
        counts = {records.NORMAL: 0, records.CAUTION: 0, records.DANGER: 0}
        for line in lines:
            counts[line.riskLevel] = counts.get(line.riskLevel, 0) + 1
        events = self.list_events(limit=1000)
        unacked = [
            e for e in events
            if e.riskLevel == records.DANGER
            and e.workflowStatus not in (records.WORKFLOW_RESOLVED, records.WORKFLOW_FALSE_POSITIVE)
        ]
        return {
            "totalLines": len(lines),
            "riskCounts": counts,
            "activeDangerEvents": len(unacked),
            "totalEvents": len(events),
            "totalAlerts": len(self.list_alerts(limit=1000)),
            "totalSmsRecipients": len(self.list_sms_recipients()),
            "totalVessels": len(self.list_vessels()),
            "totalBollards": len(self.list_bollards()),
            "generatedAt": utcnow_iso(),
        }


# --- dict -> record rehydration (shared by DynamoDB backend) -----------------
def _zone_from_dict(d):
    if not d:
        return None
    return records.SnapbackZone(
        radiusMeters=d["radiusMeters"],
        polygon=[records.Point(x=p["x"], y=p["y"]) for p in d["polygon"]],
    )


def _line_from_dict(d: dict) -> LineStatus:
    layout = d.get("layout", {})
    sensor_mode = d.get("sensorMode", records.SENSOR_PENDING)
    return LineStatus(
        lineId=d["lineId"],
        siteId=d["siteId"],
        berthId=d["berthId"],
        riskLevel=d["riskLevel"],
        riskScore=d["riskScore"],
        updatedAt=d["updatedAt"],
        layout=LineLayout(
            anchorX=layout.get("anchorX", 0.0),
            anchorY=layout.get("anchorY", 0.0),
            headingDeg=layout.get("headingDeg", 0.0),
        ),
        lastEventId=d.get("lastEventId"),
        snapbackZone=_zone_from_dict(d.get("snapbackZone")),
        deviceOnline=(
            bool(d.get("deviceOnline", False))
            if sensor_mode != records.SENSOR_PENDING
            else False
        ),
        lastSeenAt=d.get("lastSeenAt"),
        lastMeasurementAt=d.get("lastMeasurementAt"),
        statusMeasurementAt=d.get("statusMeasurementAt"),
        sensorMode=sensor_mode,
        sensorId=d.get("sensorId"),
        sensorBoundAt=d.get("sensorBoundAt"),
        bollardId=d.get("bollardId"),
        vesselId=d.get("vesselId"),
        tension=d.get("tension"),
    )


def _bollard_from_dict(d: dict) -> BollardRecord:
    return BollardRecord(
        bollardId=d["bollardId"],
        siteId=d.get("siteId", ""),
        berthId=d.get("berthId", ""),
        positionM=float(d.get("positionM", 0.0)),
        createdAt=d.get("createdAt", ""),
        updatedAt=d.get("updatedAt", ""),
        label=d.get("label"),
        twinSlot=(int(d["twinSlot"]) if d.get("twinSlot") is not None else None),
        source=d.get("source"),
    )


def _vessel_from_dict(d: dict) -> VesselRecord:
    return VesselRecord(
        vesselId=d["vesselId"],
        name=d["name"],
        siteId=d.get("siteId", ""),
        berthId=d.get("berthId", ""),
        createdAt=d.get("createdAt", ""),
        updatedAt=d.get("updatedAt", ""),
        imo=d.get("imo"),
        vesselType=d.get("vesselType"),
        lengthOverallM=d.get("lengthOverallM"),
        lat=d.get("lat"),
        lon=d.get("lon"),
        status=d.get("status", "BERTHED"),
        callSign=d.get("callSign"),
        nationality=d.get("nationality"),
        grossTonnage=d.get("grossTonnage"),
        portCallArrivedAt=d.get("portCallArrivedAt"),
        source=d.get("source"),
        portMisDepartedAt=d.get("portMisDepartedAt"),
    )


def _event_from_dict(d: dict) -> EventRecord:
    return EventRecord(
        eventId=d["eventId"],
        traceId=d["traceId"],
        lineId=d["lineId"],
        siteId=d["siteId"],
        berthId=d["berthId"],
        riskLevel=d["riskLevel"],
        riskScore=d["riskScore"],
        classProbabilities=d.get("classProbabilities", {}),
        modelVersion=d.get("modelVersion", ""),
        occurredAt=d["occurredAt"],
        createdAt=d["createdAt"],
        features=d.get("features", {}),
        context=d.get("context", {}),
        snapbackZone=_zone_from_dict(d.get("snapbackZone")),
        alertMessage=d.get("alertMessage"),
        responseGuidance=d.get("responseGuidance"),
        acknowledged=d.get("acknowledged", False),
        acknowledgedAt=d.get("acknowledgedAt"),
        workflowStatus=d.get("workflowStatus", records.WORKFLOW_NEW),
        workflowUpdatedAt=d.get("workflowUpdatedAt"),
        workflowNote=d.get("workflowNote"),
        handledBy=d.get("handledBy"),
    )


def _alert_from_dict(d: dict) -> AlertRecord:
    return AlertRecord(
        alertId=d["alertId"],
        eventId=d["eventId"],
        lineId=d["lineId"],
        riskLevel=d["riskLevel"],
        message=d["message"],
        channel=d["channel"],
        sentAt=d["sentAt"],
        traceId=d["traceId"],
        messageId=d.get("messageId"),
        smsRecipientCount=int(d.get("smsRecipientCount", 0)),
    )


def _sms_recipient_from_dict(d: dict) -> SmsRecipientRecord:
    return SmsRecipientRecord(
        recipientId=d["recipientId"],
        name=d["name"],
        phoneNumber=d["phoneNumber"],
        siteId=d.get("siteId"),
        berthId=d.get("berthId"),
        role=d.get("role"),
        enabled=bool(d.get("enabled", True)),
        smsOptIn=bool(d.get("smsOptIn", True)),
        notes=d.get("notes"),
        lastNotifiedAt=d.get("lastNotifiedAt"),
        createdAt=d.get("createdAt", ""),
        updatedAt=d.get("updatedAt", ""),
    )


# --- singleton ---------------------------------------------------------------
_repository: Optional[InMemoryAppRepository] = None


def get_repository() -> InMemoryAppRepository:
    global _repository
    if _repository is None:
        _repository = DynamoAppRepository() if config.use_dynamodb() else InMemoryAppRepository()
    return _repository
