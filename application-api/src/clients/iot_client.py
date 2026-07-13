"""AWS IoT registry client used by the administrator sensor picker.

The picker must show devices that really exist in the team AWS account, not
free-form ids typed into a bollard record.  IoT Things are therefore the source
of truth for assignable hardware.  Fleet indexing is optional: when it is not
enabled, the API honestly reports connectivity as UNKNOWN instead of implying
that a registered device is currently online.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from common import config

log = logging.getLogger(__name__)


def list_piezo_sensors() -> list[dict]:
    """Return IoT Things that can be assigned as piezoelectric sensors."""
    if not config.iot_sensor_discovery_enabled():
        return []

    import boto3
    from botocore.exceptions import ClientError

    client = boto3.client("iot", region_name=config.AWS_REGION)
    sensors: list[dict] = []
    paginator = client.get_paginator("list_things")
    for page in paginator.paginate():
        for thing in page.get("things", []):
            thing_name = thing["thingName"]
            attributes = thing.get("attributes") or {}
            configured_kind = (
                attributes.get("sensorKind")
                or attributes.get("sensorType")
                or "PIEZO"
            ).upper()
            if configured_kind not in ("PIEZO", "PIEZOELECTRIC"):
                continue

            connectivity = "UNKNOWN"
            last_connected_at = None
            try:
                state = client.get_thing_connectivity_data(thingName=thing_name)
                connectivity = "CONNECTED" if state.get("connected") else "DISCONNECTED"
                timestamp = state.get("timestamp")
                if hasattr(timestamp, "isoformat"):
                    last_connected_at = timestamp.isoformat()
                elif timestamp is not None:
                    # IoT connectivity timestamps are epoch milliseconds.
                    last_connected_at = datetime.fromtimestamp(
                        float(timestamp) / 1000.0,
                        tz=timezone.utc,
                    ).isoformat()
            except ClientError as exc:
                # GetThingConnectivityData requires fleet indexing.  The
                # registry list remains useful and truthful without it.
                if exc.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
                    log.warning("IoT connectivity lookup failed for %s: %s", thing_name, exc)

            sensors.append(
                {
                    "sensorId": thing_name,
                    "thingName": thing_name,
                    "displayName": attributes.get("displayName") or thing_name,
                    "sensorKind": "PIEZO",
                    "source": "AWS_IOT_CORE",
                    "registrationStatus": "REGISTERED",
                    "connectivityStatus": connectivity,
                    "lastConnectedAt": last_connected_at,
                    "siteId": attributes.get("siteId"),
                    "berthId": attributes.get("berthId"),
                }
            )

    return sorted(sensors, key=lambda sensor: sensor["displayName"].lower())
