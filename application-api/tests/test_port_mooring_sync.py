from __future__ import annotations

import unittest

from models import records
from repositories.app_repository import InMemoryAppRepository, _bollard_from_dict, _vessel_from_dict
from services import command_service as cmd
from services import port_mooring_sync as sync


def _port(cs: str, loa: float | None = 178.0, arrived: str = "2026-11-23T08:00:00+09:00") -> dict:
    return {"callSign": cs, "name": f"SHIP {cs}", "type": "풀컨테이너선", "nationality": "파나마",
            "grossTonnage": 28000, "berth": "신선대부두 3선석", "arrivedAt": arrived, "loaEstimateM": loa}


def _dep(cs: str, at: str = "2026-11-24T06:00:00+09:00") -> dict:
    return {"callSign": cs, "event": "DEPARTURE", "at": at}


def _mine(repo, cs: str):
    vid = sync.vessel_id(cs)
    return ([l for l in repo.list_lines() if l.vesselId == vid],
            [b for b in repo.list_bollards() if b.bollardId.startswith(f"pmb-{cs}-")])


class PortMooringSyncTest(unittest.TestCase):
    """In-port Port-MIS ships get a sensorless mooring set; departures need a Port-MIS report."""

    def setUp(self) -> None:
        self.repo = InMemoryAppRepository(seed=False)

    def test_line_count_follows_loa(self) -> None:
        self.assertEqual([sync.line_count(x) for x in (90, 150, 250, 330, None)], [6, 8, 10, 12, 8])

    def test_in_port_ship_is_moored_with_sensorless_lines(self) -> None:
        out = sync.sync(self.repo, {"inPort": [_port("3FAB1")], "events": []})
        self.assertEqual(out["moored"], ["pm-3FAB1"])
        v = self.repo.get_vessel("pm-3FAB1")
        self.assertEqual((v.status, v.source, v.callSign, v.berthId), ("BERTHED", "PORT_MIS", "3FAB1", "신선대부두 3선석"))
        lines, bollards = _mine(self.repo, "3FAB1")
        self.assertEqual((len(lines), len(bollards)), (8, 4))
        self.assertTrue(all(l.sensorMode == records.SENSOR_PENDING and l.riskLevel == records.NORMAL for l in lines))
        held = [sum(1 for l in lines if l.bollardId == b.bollardId) for b in bollards]
        self.assertTrue(all(n <= cmd.MAX_LINES_PER_BOLLARD for n in held))  # port-safety limit kept
        self.assertEqual(_vessel_from_dict(v.to_dict()).to_dict(), v.to_dict())  # DynamoDB mapping keeps source
        self.assertEqual(_bollard_from_dict(bollards[0].to_dict()).source, "PORT_MIS")

    def test_second_run_changes_nothing(self) -> None:
        data = {"inPort": [_port("3FAB1")], "events": []}
        sync.sync(self.repo, data)
        out = sync.sync(self.repo, data)
        self.assertEqual(out["moored"], [])
        self.assertEqual(len(self.repo.list_lines()), 8)

    def test_operator_registered_ship_is_not_duplicated(self) -> None:
        cmd.create_vessel(self.repo, {"name": "MINE", "callSign": "3FAB1", "berthId": "PNC-1"})
        out = sync.sync(self.repo, {"inPort": [_port("3FAB1")], "events": []})
        self.assertEqual(out["moored"], [])
        self.assertIsNone(self.repo.get_vessel("pm-3FAB1"))

    def test_in_port_vessel_without_lines_is_adopted_keeping_operator_fields(self) -> None:
        mine = cmd.create_vessel(self.repo, {"name": "MY NAME", "callSign": "3FAB1", "berthId": "감만부두 2선석",
                                             "lengthOverallM": 95})
        out = sync.sync(self.repo, {"inPort": [_port("3FAB1", loa=178.0)], "events": []})
        self.assertEqual((out["moored"], out["adopted"]), ([], [mine["vesselId"]]))
        v = self.repo.get_vessel(mine["vesselId"])
        self.assertEqual((v.name, v.berthId, v.lengthOverallM, v.source), ("MY NAME", "감만부두 2선석", 95, "PORT_MIS"))
        lines = [l for l in self.repo.list_lines() if l.vesselId == mine["vesselId"]]
        self.assertEqual(len(lines), 6)  # set sized by the operator's LOA (95 m), not the estimate
        self.assertEqual(sync.sync(self.repo, {"inPort": [_port("3FAB1")], "events": []})["adopted"], [])

    def test_vessel_holding_a_line_is_not_adopted(self) -> None:
        mine = cmd.create_vessel(self.repo, {"name": "MINE", "callSign": "3FAB1"})
        bollard = cmd.create_bollard(self.repo, {"siteId": "busan", "berthId": "B"})
        cmd.create_line(self.repo, {"siteId": "busan", "berthId": "B", "bollardId": bollard["bollardId"],
                                    "vesselId": mine["vesselId"]})
        self.assertEqual(sync.sync(self.repo, {"inPort": [_port("3FAB1")], "events": []})["adopted"], [])

    def test_departure_report_departs_and_removes_the_set(self) -> None:
        sync.sync(self.repo, {"inPort": [_port("3FAB1")], "events": []})
        out = sync.sync(self.repo, {"inPort": [], "events": [_dep("3FAB1")]})
        self.assertEqual(out["departed"], ["pm-3FAB1"])
        self.assertEqual(self.repo.get_vessel("pm-3FAB1").status, "DEPARTED")
        self.assertEqual(_mine(self.repo, "3FAB1")[1], [])
        self.assertEqual(self.repo.list_lines(), [])

    def test_missing_without_departure_report_is_left_alone(self) -> None:
        sync.sync(self.repo, {"inPort": [_port("3FAB1")], "events": []})
        out = sync.sync(self.repo, {"inPort": [], "events": [_dep("3FAB1", "2026-11-20T06:00:00+09:00")]})  # older call
        self.assertEqual(out["departed"], [])
        self.assertEqual(self.repo.get_vessel("pm-3FAB1").status, "BERTHED")

    def test_sensor_bound_or_operator_vessel_only_gets_a_notice(self) -> None:
        sync.sync(self.repo, {"inPort": [_port("3FAB1")], "events": []})
        line = _mine(self.repo, "3FAB1")[0][0]
        line.sensorMode, line.sensorId = records.SENSOR_DEVICE, "ae-node-1"
        self.repo.upsert_line_status(line)
        mine = cmd.create_vessel(self.repo, {"name": "MINE", "callSign": "D7XY",
                                             "portCallArrivedAt": "2026-11-22T08:00:00+09:00"})
        out = sync.sync(self.repo, {"inPort": [], "events": [_dep("3FAB1"), _dep("D7XY")]})
        self.assertEqual(sorted(out["notified"]), sorted(["pm-3FAB1", mine["vesselId"]]))
        v = self.repo.get_vessel("pm-3FAB1")
        self.assertEqual((v.status, v.portMisDepartedAt), ("BERTHED", "2026-11-24T06:00:00+09:00"))
        self.assertEqual(len(_mine(self.repo, "3FAB1")[0]), 8)  # nothing removed
        done = cmd.depart_vessel(self.repo, mine["vesselId"])["vessel"]
        self.assertNotIn("portMisDepartedAt", done)  # operator departure clears the notice

    def test_tension_mapped_line_blocks_auto_departure(self) -> None:
        sync.sync(self.repo, {"inPort": [_port("3FAB1")], "events": []})
        line = _mine(self.repo, "3FAB1")[0][0]
        line.tension = {"channel": 1, "link": "OK", "observedAt": "2026-11-30T01:00:00.000Z"}
        self.repo.upsert_line_status(line)
        out = sync.sync(self.repo, {"inPort": [], "events": [_dep("3FAB1")]})
        self.assertEqual((out["departed"], out["notified"]), ([], ["pm-3FAB1"]))
        self.assertEqual(len(_mine(self.repo, "3FAB1")[0]), 8)  # nothing removed

    def test_operator_departure_leftovers_are_swept(self) -> None:
        sync.sync(self.repo, {"inPort": [_port("3FAB1")], "events": []})
        cmd.depart_vessel(self.repo, "pm-3FAB1")  # releases lines, keeps them
        self.assertEqual(len(self.repo.list_lines()), 8)
        out = sync.sync(self.repo, {"inPort": [], "events": []})
        self.assertEqual(out["swept"], ["pm-3FAB1"])
        self.assertEqual((self.repo.list_lines(), self.repo.list_bollards()), ([], []))

    def test_rearrival_reuses_the_vessel(self) -> None:
        sync.sync(self.repo, {"inPort": [_port("3FAB1")], "events": []})
        sync.sync(self.repo, {"inPort": [], "events": [_dep("3FAB1")]})
        out = sync.sync(self.repo, {"inPort": [_port("3FAB1", arrived="2026-11-25T08:00:00+09:00")],
                                    "events": [_dep("3FAB1")]})
        self.assertEqual(out["moored"], ["pm-3FAB1"])
        v = self.repo.get_vessel("pm-3FAB1")
        self.assertEqual((v.status, v.portCallArrivedAt), ("BERTHED", "2026-11-25T08:00:00+09:00"))

    def test_stale_snapshot_changes_nothing(self) -> None:
        self.assertEqual(sync.sync(self.repo, {"stale": True, "inPort": [_port("3FAB1")]}), {"skipped": "stale"})
        self.assertEqual(self.repo.list_vessels(), [])


if __name__ == "__main__":
    unittest.main()
