from __future__ import annotations

import os
import unittest
from datetime import datetime

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-2")

from clients import khoa_client  # noqa: E402
from common.errors import AppError  # noqa: E402
from services import marine_service as ms  # noqa: E402

NOW = datetime(2026, 11, 24, 14, 35, tzinfo=ms.KST)


def _obs(hhmm: str, tide: float, day: str = "2026-11-24") -> dict:
    return {
        "obsvtrNm": "부산", "lat": 35.09638, "lot": 129.03527, "obsrvnDt": f"{day} {hhmm}",  # real format: no seconds
        "bscTdlvHgt": tide, "wspd": 6.2, "wndrct": 315, "maxMmntWspd": 9.8,
        "artmp": 12.1, "atmpr": 1021.3, "wtem": 17.4, "crsp": "-", "crdir": None,
    }


def _fake(obs_by_day: dict, tides_by_day: dict, calls: list | None = None):
    def fetch(path: str, params: dict) -> list:
        if calls is not None:
            calls.append((path, params["reqDate"]))
        table = obs_by_day if path == ms.OBS_PATH else tides_by_day
        return table.get(params["reqDate"], [])
    return fetch


TIDES = {  # real API returns extrSe as a string
    "20261124": [
        {"predcDt": "2026-11-24 09:12", "predcTdlvVl": 118.0, "extrSe": "1"},
        {"predcDt": "2026-11-24 15:40", "predcTdlvVl": 21.0, "extrSe": "4"},
    ],
    "20261125": [{"predcDt": "2026-11-25 03:05", "predcTdlvVl": 125.0, "extrSe": "1"}],
}


class ParseItemsTest(unittest.TestCase):
    def test_wrapped_list_and_single_item(self) -> None:
        many = {"response": {"header": {"resultCode": "00"}, "body": {"items": {"item": [{"a": 1}, {"a": 2}]}}}}
        one = {"header": {"resultCode": "00", "resultMsg": "NORMAL_SERVICE"}, "body": {"items": {"item": {"a": 1}}}}  # real envelope: no "response" wrapper
        empty = {"header": {"resultCode": "00"}, "body": {"items": ""}}
        self.assertEqual(len(khoa_client.parse_items(many)), 2)
        self.assertEqual(khoa_client.parse_items(one), [{"a": 1}])
        self.assertEqual(khoa_client.parse_items(empty), [])

    def test_error_code_raises(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "30"):
            khoa_client.parse_items({"header": {"resultCode": "30", "resultMsg": "SERVICE KEY IS NOT REGISTERED"}})


class BuildTest(unittest.TestCase):
    def test_latest_observation_trend_and_next_tide(self) -> None:
        obs = {"20261124": [_obs("14:30", 60), _obs("13:50", 80), _obs("14:00", 75), _obs("14:50", 10)]}
        out = ms.build(_fake(obs, TIDES), NOW)
        self.assertEqual(out["observedAt"], "2026-11-24T14:30:00+09:00")  # 14:50 is in the future
        self.assertEqual(out["tideCm"], 60.0)
        self.assertEqual(out["tideTrend"], "FALLING")  # vs 14:00 (75 cm)
        self.assertEqual(out["nextTide"], {"type": "LOW", "at": "2026-11-24T15:40:00+09:00", "levelCm": 21.0})
        self.assertIsNone(out["currentSpeedMs"])  # "-" from a missing sensor
        self.assertEqual(out["station"]["code"], "DT_0005")

    def test_falls_back_to_yesterday_and_tomorrow(self) -> None:
        early = datetime(2026, 11, 24, 0, 3, tzinfo=ms.KST)
        late = {"20261123": [_obs("23:30", 50, "2026-11-23"), _obs("23:50", 51, "2026-11-23")]}
        tides = {"20261124": [], "20261125": TIDES["20261125"]}
        out = ms.build(_fake(late, tides), early)
        self.assertEqual(out["observedAt"], "2026-11-23T23:50:00+09:00")
        self.assertIsNone(out["tideTrend"])  # no sample 30 min before 23:50
        self.assertEqual(out["nextTide"]["type"], "HIGH")


class CacheTest(unittest.TestCase):
    def setUp(self) -> None:
        ms._cache.update(at=0.0, value=None)

    def test_cache_hit_then_stale_on_failure(self) -> None:
        calls: list = []
        ok = _fake({"20261124": [_obs("14:30", 60)]}, TIDES, calls)
        t0 = NOW.timestamp()
        first = ms.marine_context(ok, lambda: t0)
        n = len(calls)
        self.assertIs(ms.marine_context(ok, lambda: t0 + 60), first)  # within TTL: no upstream call
        self.assertEqual(len(calls), n)

        def boom(path: str, params: dict) -> list:
            raise OSError("timeout")

        stale = ms.marine_context(boom, lambda: t0 + ms.CACHE_TTL_SEC + 1)
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["tideCm"], 60.0)

    def test_failure_without_cache_is_503(self) -> None:
        with self.assertRaises(AppError) as ctx:
            ms.marine_context(lambda p, q: [], lambda: NOW.timestamp())
        self.assertEqual(ctx.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
