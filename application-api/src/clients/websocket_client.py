"""API Gateway WebSocket push client (mock fallback locally).

Broadcasts a message to all stored connection ids. Stale connections (410 Gone)
are pruned from the repository.
"""
from __future__ import annotations

import json
import logging
from typing import Iterable

from common import config

log = logging.getLogger(__name__)


def broadcast(connection_ids: Iterable[str], message: dict, on_stale=None) -> int:
    """Send ``message`` to every connection id. Returns the delivered count.

    ``on_stale(connection_id)`` is invoked for connections that are gone so the
    caller can drop them from storage.
    """
    ids = list(connection_ids)
    if not config.use_websocket():
        log.info("[MOCK WS] broadcast type=%s to %d connection(s)", message.get("type"), len(ids))
        return len(ids)

    import boto3
    from botocore.exceptions import ClientError

    client = boto3.client(
        "apigatewaymanagementapi",
        endpoint_url=config.WEBSOCKET_ENDPOINT,
        region_name=config.AWS_REGION,
    )
    data = json.dumps(message, ensure_ascii=False).encode("utf-8")
    delivered = 0
    for cid in ids:
        try:
            client.post_to_connection(ConnectionId=cid, Data=data)
            delivered += 1
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("GoneException", "410"):
                if on_stale:
                    on_stale(cid)
            else:
                log.warning("post_to_connection failed for %s: %s", cid, exc)
    return delivered
