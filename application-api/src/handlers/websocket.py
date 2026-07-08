"""WebSocket Lambda entry point (app-websocket-broadcast / connection mgmt).

Handles $connect and $disconnect routes for the API Gateway WebSocket API by
registering / removing connection ids in the repository. Realtime pushes to
these connections are performed by the services via services.realtime.
"""
from __future__ import annotations

import logging

from repositories.app_repository import get_repository

log = logging.getLogger(__name__)


def handler(event, context=None):
    repo = get_repository()
    ctx = event.get("requestContext", {})
    route = ctx.get("routeKey", "")
    connection_id = ctx.get("connectionId", "")

    if route == "$connect":
        repo.add_connection(connection_id)
        log.info("ws connect %s", connection_id)
    elif route == "$disconnect":
        repo.remove_connection(connection_id)
        log.info("ws disconnect %s", connection_id)

    return {"statusCode": 200}
