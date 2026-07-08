"""Realtime WebSocket broadcast helper.

Wraps the WebSocket client with the connection registry from the repository so
services can push a ws-risk-message.v1 without knowing about connections.
"""
from __future__ import annotations

from clients import websocket_client


def push(repo, message: dict) -> int:
    """Broadcast a WebSocket message to all registered connections."""
    connections = repo.list_connections()
    return websocket_client.broadcast(
        connections,
        message,
        on_stale=repo.remove_connection,
    )
