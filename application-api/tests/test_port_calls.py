from __future__ import annotations

import os
import unittest
from unittest.mock import patch
from datetime import datetime

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-2")

from clients import port_mis_client  # noqa: E402
from common.errors import AppError  # noqa: E402
from services import port_call_service as pcs  # noqa: E402

NOW = datetime(2026, 11, 24, 2, 0, tzinfo=pcs.KST)


def _item(clsgn: str, name: str, kind: str, details: str, co: str = "001") -> str:
    return (
        f"<item><prtAgCd>020</prtAgCd><prtAgNm>부산</prtAgNm><etryptYear>2026</etryptYear><etryptCo>{co}</etryptCo>"
        f"<clsgn>{clsgn}</clsgn><vsslNm>{name}</vsslNm><vsslNltyCd>PA</vsslNltyCd><vsslNltyNm>파나마</vsslNltyNm>"
        f"<vsslKndCd>11</vsslKndCd><vsslKndNm>{kind}</vsslKndNm><details>{details}</details></item>"
    )


def _arr(dt: str, berth: str, gt: str = "54000", eta: str = "") -> str:
    return (
        f"<detail><reqstSeNm>최종</reqstSeNm><etryndNm>입항</etryndNm><etryptDt>{dt}</etryptDt>"
        f"<laidupFcltyNm>{berth}</laidupFcltyNm><grtg>{gt}</grtg><intrlGrtg>{gt}</intrlGrtg>"
        f"<tkoffPrrrnDt>{eta}</tkoffPrrrnDt></detail>"
    )


def _dep(dt: str) -> str:
    return f"<detail><reqstSeNm>최종</reqstSeNm><etryndNm>출항</etryndNm><tkoffDt>{dt}</tkoffDt></detail>"


def _xml(items: list[str], total: int) -> str:
    # real envelope (2026-11-24 call): <response><header>…</header><body><items>…</items><totalCount>
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><response><header><resultCode>00</resultCode>'
        f"<resultMsg>NORMAL_SERVICE</resultMsg></header><body><items>{''.join(items)}</items>"
        f"<numOfRows>50</numOfRows><pageNo>1</pageNo><totalCount>{total}</totalCount></body></response>"
    )


ITEMS = [
    _item("3FAB1", "HYUNDAI PRIDE", "컨테이너선", _arr("2026-11-23T08:00:00+09:00", "신선대부두 3선석", eta="2026-11-25T06:00:00+09:00")),
    _item("9VCD2", "PAN BULKER", "산물선", _arr("2026-11-22T10:00:00+09:00", "감만부두 2선석", "32000") + _dep("2026-11-23T20:00:00+09:00")),
    _item("111035", "씨에이치제이600호", "공사(작업)용 부선", _arr("2026-11-22T00:00:00+09:00", "감천 6부두 2선석", "2305")),
    _item("D7XY", "GAMCHEON TRADER", "일반화물선", _arr("2026-11-23T09:00:00+09:00", "감천 2부두 1선석")),
    _item("V7TK", "OCEAN TANKER", "석유제품운반선", _arr("2026-11-24T09:00:00+09:00", "자성대부두 1선석")),  # future
    _item("DS01", "DS ACHIEVE", "일반화물선", _arr("2026-11-23T07:00:00+09:00", "감천 중앙부두 2선석")),  # 감천, not North Port
]


class ParseTest(unittest.TestCase):
    def test_parse_envelope_and_details(self) -> None:
        calls, total = port_mis_client.parse(_xml(ITEMS[:2], 2))
        self.assertEqual(total, 2)
        self.assertEqual(calls[0]["vsslNm"], "HYUNDAI PRIDE")
        self.assertEqual(calls[1]["details"][1]["etryndNm"], "출항")

    def test_error_code_raises(self) -> None:
        bad = "<response><header><resultCode>30</resultCode><resultMsg>SERVICE KEY IS NOT REGISTERED</resultMsg></header></response>"
        with self.assertRaisesRegex(RuntimeError, "30"):
            port_mis_client.parse(bad)


class SummarizeTest(unittest.TestCase):
    def test_north_port_cargo_in_port_and_recent(self) -> None:
        calls, _ = port_mis_client.parse(_xml(ITEMS, len(ITEMS)))
        out = pcs.summarize(calls, NOW)
        names = [v["name"] for v in out["inPort"]]
        self.assertEqual(names, ["HYUNDAI PRIDE"])  # departed, barge, Gamcheon and future arrival excluded
        v = out["inPort"][0]
        self.assertEqual((v["kind"], v["grossTonnage"], v["berth"]), ("container", 54000, "신선대부두 3선석"))
        self.assertEqual(v["departureEta"], "2026-11-25T06:00:00+09:00")
        events = [(e["name"], e["event"]) for e in out["recent"]]
        self.assertEqual(events, [("PAN BULKER", "DEPARTURE"), ("HYUNDAI PRIDE", "ARRIVAL")])

    def test_ship_kind_mapping(self) -> None:
        self.assertEqual(pcs.ship_kind("석유제품운반선"), "tanker")
        self.assertEqual(pcs.ship_kind("산물선"), "bulk")
        self.assertEqual(pcs.ship_kind("자동차운반선"), "generic")


class CollectAndCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        pcs._cache.update(at=0.0, value=None)

    def test_pages_until_total_then_cache_then_stale(self) -> None:
        pages = {1: ITEMS[:3], 2: ITEMS[3:]}
        calls: list[int] = []

        def page(n: int):
            calls.append(n)
            return port_mis_client.parse(_xml(pages.get(n, []), len(ITEMS)))

        t0 = NOW.timestamp()
        with patch.object(port_mis_client, "PAGE_SIZE", 3):  # fixture pages hold 3 reports
            first = pcs.port_calls(page, lambda: t0)
        self.assertEqual((sorted(calls), first["reportsScanned"], first["truncated"]), ([1, 2], 6, False))
        self.assertIs(pcs.port_calls(page, lambda: t0 + 60), first)

        def boom(n: int):
            raise OSError("timeout")

        stale = pcs.port_calls(boom, lambda: t0 + pcs.CACHE_TTL_SEC + 1)
        self.assertTrue(stale["stale"])

    def test_failure_without_cache_is_503(self) -> None:
        def boom(n: int):
            raise OSError("timeout")

        with self.assertRaises(AppError) as ctx:
            pcs.port_calls(boom, lambda: NOW.timestamp())
        self.assertEqual(ctx.exception.status_code, 503)

class SnapshotTest(unittest.TestCase):
    """A cold container reads the stored snapshot instead of paging Port-MIS; the sync always goes live."""

    def setUp(self) -> None:
        from repositories import app_repository
        pcs._cache.update(at=0.0, value=None)
        self._repo = patch.object(app_repository, "_repository", app_repository.InMemoryAppRepository(seed=False))
        self._repo.start()

    def tearDown(self) -> None:
        self._repo.stop()
        pcs._cache.update(at=0.0, value=None)

    def _pages(self, calls: list[int]):
        def fetch(code, sde, ede, n, timeout=10.0):
            calls.append(n)
            return port_mis_client.parse(_xml(ITEMS if n == 1 else [], len(ITEMS)))
        return fetch

    def test_live_fetch_saves_and_cold_container_reads_snapshot(self) -> None:
        from services import snapshot_store
        calls: list[int] = []
        t0 = NOW.timestamp()
        with patch.object(port_mis_client, "fetch_page", self._pages(calls)), patch.object(port_mis_client, "PAGE_SIZE", 50):
            first = pcs.port_calls(clock=lambda: t0, refresh=True)
        self.assertEqual(calls, [1])
        saved = snapshot_store.load(pcs.SNAPSHOT, 60, lambda: t0 + 1)
        self.assertEqual(saved[0]["fetchedAt"], first["fetchedAt"])

        pcs._cache.update(at=0.0, value=None)  # another (cold) container
        with patch.object(port_mis_client, "fetch_page", side_effect=AssertionError("no live fetch")):
            again = pcs.port_calls(clock=lambda: t0 + 300)
        self.assertEqual(again["fetchedAt"], first["fetchedAt"])

    def test_old_snapshot_falls_back_to_live(self) -> None:
        from services import snapshot_store
        t0 = NOW.timestamp()
        snapshot_store.save(pcs.SNAPSHOT, {"fetchedAt": "old", "inPort": []}, lambda: t0)
        calls: list[int] = []
        with patch.object(port_mis_client, "fetch_page", self._pages(calls)), patch.object(port_mis_client, "PAGE_SIZE", 50):
            fresh = pcs.port_calls(clock=lambda: t0 + pcs.SNAPSHOT_MAX_AGE_SEC + 1)
        self.assertEqual(calls, [1])
        self.assertNotEqual(fresh["fetchedAt"], "old")


if __name__ == "__main__":
    unittest.main()
