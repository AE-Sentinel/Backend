from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-2")

from clients import port_mis_client  # noqa: E402
from common.errors import AppError  # noqa: E402
from models.records import AlertRecord, EventRecord, VesselRecord  # noqa: E402
from repositories.app_repository import InMemoryAppRepository  # noqa: E402
from services import north_port as np  # noqa: E402
from services import port_call_service as pcs  # noqa: E402
from services import port_log_service as pls  # noqa: E402

KST = pcs.KST
NOW = datetime(2026, 11, 24, 12, 0, tzinfo=KST)


class PilotageTest(unittest.TestCase):
    def test_thresholds(self) -> None:
        self.assertEqual(np.pilotage_status(None, None)["status"], "UNKNOWN")
        self.assertEqual(np.pilotage_status(11.9, 14.9)["status"], "NORMAL")
        self.assertEqual(np.pilotage_status(12.0, 12.0)["status"], "APPROACHING")  # 80 % of 15
        self.assertEqual(np.pilotage_status(9.0, 15.0)["status"], "APPROACHING")  # gust at the limit
        self.assertEqual(np.pilotage_status(15.0, 15.0)["status"], "EXCEEDED")

    def test_crossings_report_status_changes_only(self) -> None:
        t = [NOW + timedelta(minutes=10 * i) for i in range(5)]
        series = [(t[0], 8, 10), (t[1], 12.5, 14), (t[2], 13, 15), (t[3], 15.2, 18), (t[4], 9, 11)]
        out = np.wind_crossings(series)
        self.assertEqual([(c["from"], c["to"]) for c in out],
                         [("NORMAL", "APPROACHING"), ("APPROACHING", "EXCEEDED"), ("EXCEEDED", "NORMAL")])
        self.assertEqual(out[0]["at"], t[1].isoformat())


class ExposureTest(unittest.TestCase):
    def test_beam_component_and_off_berth(self) -> None:
        seaward = 200
        land = np.exposure(10, seaward + 180, seaward)  # from the land: straight on the beam, pushes off
        self.assertEqual((land["beamMs"], land["beamFraction"], land["offBerth"], land["high"]), (10.0, 1.0, True, True))
        sea = np.exposure(10, seaward, seaward)  # from the water: onto the fenders
        self.assertFalse(sea["offBerth"])
        along = np.exposure(10, seaward + 90, seaward)  # along the quay: no beam load
        self.assertEqual((along["beamMs"], along["high"]), (0.0, False))
        diag = np.exposure(10, seaward + 180 + 45, seaward)  # 45° off the beam: still "high"
        self.assertEqual((diag["beamFraction"], diag["high"]), (0.71, True))
        self.assertIsNone(np.exposure(None, 90, seaward))


class BerthTest(unittest.TestCase):
    def test_terminal_matching(self) -> None:
        self.assertEqual(np.terminal_for("감만부두 4선석(신선대감만터미널)")["key"], "감만")
        self.assertEqual(np.terminal_for("신감만부두 2선석")["key"], "신감만")
        self.assertEqual(np.terminal_for("5부두 52선석(양곡부두)")["berthM"], 371)
        self.assertEqual(np.terminal_for("신선대부두 3선석")["berthM"], 300)
        self.assertIsNone(np.terminal_for("감천 6부두 2선석"))

    def test_dims_and_check(self) -> None:
        self.assertEqual(np.estimate_dims(9940), (140, 22.4))  # 1,000 TEU feeder ~140 m
        self.assertIsNone(np.estimate_dims(None))
        self.assertEqual(np.berth_check(140, 22.4, 300), {"status": "PASS", "requiredM": 174, "berthM": 300})
        self.assertEqual(np.berth_check(250, 40, 300)["status"], "MARGINAL")  # needs 310 m, 300 ≥ 279
        self.assertEqual(np.berth_check(300, 48, 300)["status"], "FAIL")  # needs 372 m
        self.assertEqual(np.berth_check(None, None, 300)["status"], "UNKNOWN")


def _xml(items: str, total: int) -> str:
    return (
        '<response><header><resultCode>00</resultCode></header><body><items>' + items
        + f"</items><totalCount>{total}</totalCount></body></response>"
    )


def _item(clsgn: str, name: str, arrived: str, berth: str, gt: int, dep: str = "") -> str:
    d = (f"<detail><reqstSeNm>최종</reqstSeNm><etryndNm>입항</etryndNm><etryptDt>{arrived}</etryptDt>"
         f"<laidupFcltyNm>{berth}</laidupFcltyNm><grtg>{gt}</grtg><intrlGrtg>{gt}</intrlGrtg></detail>")
    if dep:
        d += f"<detail><reqstSeNm>최종</reqstSeNm><etryndNm>출항</etryndNm><tkoffDt>{dep}</tkoffDt></detail>"
    return (f"<item><clsgn>{clsgn}</clsgn><etryptYear>2026</etryptYear><etryptCo>001</etryptCo><vsslNm>{name}</vsslNm>"
            f"<vsslNltyNm>파나마</vsslNltyNm><vsslKndNm>풀컨테이너선</vsslKndNm><details>{d}</details></item>")


ITEMS = (
    _item("A1", "LONG STAYER", "2026-11-20T08:00:00+09:00", "신선대부두 3선석", 28000)  # 100 h in port
    + _item("B2", "QUICK CALL", "2026-11-24T06:00:00+09:00", "감만부두 4선석(신선대감만터미널)", 9940)
    + _item("C3", "GONE", "2026-11-23T01:00:00+09:00", "신감만부두 1선석", 18000, dep="2026-11-23T20:00:00+09:00")
)


class PortCallsEnrichmentTest(unittest.TestCase):
    def setUp(self) -> None:
        pcs._cache.update(at=0.0, value=None)

    def _calls(self) -> dict:
        return pcs.port_calls(lambda n: port_mis_client.parse(_xml(ITEMS, 3)), lambda: NOW.timestamp())

    def test_long_stay_dims_and_berth(self) -> None:
        out = self._calls()
        by = {v["name"]: v for v in out["inPort"]}
        self.assertEqual(set(by), {"LONG STAYER", "QUICK CALL"})
        self.assertEqual((by["LONG STAYER"]["hoursInPort"], by["LONG STAYER"]["longStay"]), (100.0, True))
        self.assertEqual((by["QUICK CALL"]["hoursInPort"], by["QUICK CALL"]["longStay"]), (6.0, False))
        self.assertEqual(by["QUICK CALL"]["terminal"]["name"], "감만부두")
        self.assertEqual(by["QUICK CALL"]["berthCheck"]["status"], "PASS")
        self.assertEqual([(e["name"], e["event"]) for e in out["events"]],
                         [("QUICK CALL", "ARRIVAL"), ("GONE", "DEPARTURE"), ("GONE", "ARRIVAL"), ("LONG STAYER", "ARRIVAL")])

    def test_view_adds_exposure_and_hides_events(self) -> None:
        self._calls()
        marine = {"windSpeedMs": 13.0, "gustMs": 16.0, "windDirDeg": 20.0, "observedAt": "x",
                  "pilotage": np.pilotage_status(13.0, 16.0)}
        with patch.object(pcs.marine_service, "marine_context", return_value=marine), \
                patch.object(pcs, "port_calls", return_value=pcs._cache["value"]):
            view = pcs.port_calls_view()
        self.assertNotIn("events", view)
        self.assertEqual(view["wind"]["pilotage"]["status"], "APPROACHING")
        quick = next(v for v in view["inPort"] if v["name"] == "QUICK CALL")
        self.assertEqual(quick["exposure"]["beamFraction"], 1.0)  # 20° = 감만 seaward 200° + 180°: on the beam
        self.assertTrue(quick["exposure"]["offBerth"])
        self.assertEqual(len(view["terminals"]), len(np.TERMINALS))

    def test_view_survives_marine_outage(self) -> None:
        self._calls()
        with patch.object(pcs.marine_service, "marine_context", side_effect=AppError("X", "down", 503)), \
                patch.object(pcs, "port_calls", return_value=pcs._cache["value"]):
            view = pcs.port_calls_view()
        self.assertIsNone(view["wind"])
        self.assertTrue(all(v["exposure"] is None for v in view["inPort"]))


class PortLogTest(unittest.TestCase):
    def _repo(self) -> InMemoryAppRepository:
        repo = InMemoryAppRepository(seed=False)
        base = dict(traceId="t", siteId="busan", berthId="PNC", classProbabilities={}, modelVersion="m",
                    createdAt="2026-11-24T02:00:00Z")
        repo.put_event(EventRecord(eventId="e1", lineId="L-103", riskLevel="DANGER", riskScore=0.86,
                                   occurredAt="2026-11-24T02:00:00Z", **base))  # 11:00 KST
        repo.put_event(EventRecord(eventId="e2", lineId="L-101", riskLevel="NORMAL", riskScore=0.1,
                                   occurredAt="2026-11-24T02:10:00Z", **base))
        repo.put_alert(AlertRecord(alertId="a1", eventId="e1", lineId="L-103", riskLevel="DANGER", message="m",
                                   channel="SNS_EMAIL+SMS", sentAt="2026-11-24T02:00:05Z", traceId="t"))
        repo.put_vessel(VesselRecord(vesselId="v1", name="HANBADA", siteId="busan", berthId="PNC-1",
                                     createdAt="2026-11-20T00:00:00Z", updatedAt="2026-11-24T01:30:00Z", status="BERTHED"))
        return repo

    def test_merge_sorted_and_filtered(self) -> None:
        calls = {"events": [{"at": "2026-11-24T06:00:00+09:00", "event": "ARRIVAL", "name": "QUICK CALL",
                             "callSign": "B2", "type": "풀컨테이너선", "berth": "감만부두 4선석", "kind": "container",
                             "grossTonnage": 9940},
                            {"at": "2026-11-20T08:00:00+09:00", "event": "ARRIVAL", "name": "OLD", "callSign": "A1",
                             "type": "풀컨테이너선", "berth": "신선대부두 3선석"}]}
        marine = {"pilotageEvents": [{"at": "2026-11-24T09:30:00+09:00", "from": "NORMAL", "to": "APPROACHING",
                                      "windMs": 12.4, "gustMs": 15.1}]}
        out = pls.build_log(self._repo(), NOW - timedelta(hours=24), NOW, calls, marine)
        self.assertEqual([e["kind"] for e in out],
                         ["ALERT", "RISK_EVENT", "VESSEL_STATUS", "WIND_THRESHOLD", "PORT_ARRIVAL"])  # newest first
        self.assertEqual(out[1]["title"], "L-103 위험 판정")  # NORMAL event e2 excluded
        self.assertEqual(out[3]["title"], "도선 기준 정상 → 근접")

    def test_range_validation_and_outage(self) -> None:
        with self.assertRaises(AppError):
            pls.port_log(self._repo(), "2026-11-01T00:00:00+09:00", "2026-11-24T00:00:00+09:00")  # > 14 days
        with self.assertRaises(AppError):
            pls.port_log(self._repo(), "2026-11-24T10:00:00+09:00", "2026-11-24T09:00:00+09:00")
        with patch.object(pls.port_call_service, "port_calls", side_effect=AppError("X", "down", 503)), \
                patch.object(pls.marine_service, "marine_context", side_effect=AppError("Y", "down", 503)):
            out = pls.port_log(self._repo(), None, None, clock=lambda: NOW)
        self.assertEqual(out["unavailable"], ["portCalls", "marine"])
        self.assertEqual([e["kind"] for e in out["entries"]], ["ALERT", "RISK_EVENT", "VESSEL_STATUS"])


if __name__ == "__main__":
    unittest.main()
