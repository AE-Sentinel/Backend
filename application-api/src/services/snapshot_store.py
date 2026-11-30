"""Precomputed upstream snapshots (gzip JSON) in the settings table.

Port-MIS needs ~28 page requests (10-13 s) per refresh, and each Lambda
container keeps its own memory cache, so a cold REST container used to make the
operator wait. The scheduled sync (and any live fetch) saves the result here;
REST containers read it with one GetItem. Storage errors only cost the speed-up.
"""
from __future__ import annotations

import base64
import gzip
import json
import logging
import time
from typing import Callable, Optional

from repositories.app_repository import get_repository

log = logging.getLogger(__name__)
PREFIX = "snapshot:"


def save(name: str, value: dict, clock: Callable[[], float] = time.time) -> None:
    blob = base64.b64encode(gzip.compress(json.dumps(value, ensure_ascii=False).encode("utf-8"))).decode("ascii")
    try:
        get_repository().put_setting(PREFIX + name, {"savedAt": clock(), "gz": blob})
    except Exception as exc:  # best effort
        log.warning("snapshot %s not saved: %s", name, exc)


def load(name: str, max_age_sec: float, clock: Callable[[], float] = time.time) -> Optional[tuple[dict, float]]:
    """(value, savedAt epoch) when a snapshot younger than ``max_age_sec`` exists."""
    try:
        item = get_repository().get_setting(PREFIX + name)
        if not item or clock() - float(item.get("savedAt", 0)) > max_age_sec:
            return None
        return json.loads(gzip.decompress(base64.b64decode(item["gz"]))), float(item["savedAt"])
    except Exception as exc:  # a broken snapshot falls back to a live fetch
        log.warning("snapshot %s not loaded: %s", name, exc)
        return None
