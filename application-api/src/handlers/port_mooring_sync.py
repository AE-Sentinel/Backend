"""Scheduled Lambda: moor every in-port Port-MIS cargo ship in the twin (see services.port_mooring_sync)."""
from __future__ import annotations

import logging

from common.errors import AppError
from repositories.app_repository import get_repository
from services import port_call_service, port_mooring_sync

logging.getLogger().setLevel(logging.INFO)
log = logging.getLogger(__name__)


def handler(event=None, context=None):
    try:
        data = port_call_service.port_calls(refresh=True)  # also stores the snapshot REST reads
    except AppError as exc:  # Port-MIS down with no cached value: change nothing
        log.warning("port mooring sync skipped: %s", exc)
        return {"skipped": exc.code}
    result = port_mooring_sync.sync(get_repository(), data)
    log.info("port mooring sync: %s", {k: (len(v) if isinstance(v, list) else v) for k, v in result.items()})
    return result
