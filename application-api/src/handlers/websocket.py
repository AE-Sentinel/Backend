"""WebSocket Lambda entry point (app-websocket-broadcast / connection mgmt).

Handles $connect and $disconnect routes for the API Gateway WebSocket API by
registering / removing connection ids in the repository, and the ``whoami``
route that tells a client its own connection id (the AI assistant streams its
answer to that id). Realtime pushes are performed by services.realtime.
"""
from __future__ import annotations

import logging

from clients import websocket_client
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
    elif route == "whoami":
        websocket_client.broadcast([connection_id], {"type": "ws.hello", "connectionId": connection_id})

    return {"statusCode": 200}
