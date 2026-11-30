from __future__ import annotations

import unittest

from common.errors import AppError
from repositories.app_repository import InMemoryAppRepository, _vessel_from_dict
from services import command_service as cmd


class VesselPortCallRefTest(unittest.TestCase):
    """A vessel registered from a Port-MIS report keeps call sign, flag, GT and arrival time."""

    def test_create_keeps_port_reference_and_round_trips(self) -> None:
        repo = InMemoryAppRepository()
        out = cmd.create_vessel(repo, {
            "name": "SAMPLE PIONEER", "berthId": "신선대부두 3선석", "callSign": " 3FAB1 ",
            "nationality": "파나마", "grossTonnage": "28000", "portCallArrivedAt": "2026-11-23T08:00:00+09:00",
            "lengthOverallM": 197,
        })
        self.assertEqual((out["callSign"], out["nationality"], out["grossTonnage"]), ("3FAB1", "파나마", 28000.0))
        self.assertEqual(out["portCallArrivedAt"], "2026-11-23T08:00:00+09:00")
        self.assertEqual(_vessel_from_dict(out).to_dict(), out)  # DynamoDB mapping keeps the new fields

    def test_fields_are_optional_and_updatable(self) -> None:
        repo = InMemoryAppRepository()
        out = cmd.create_vessel(repo, {"name": "PLAIN"})
        self.assertNotIn("callSign", out)  # absent fields stay out of the payload (old clients unchanged)
        upd = cmd.update_vessel(repo, out["vesselId"], {"callSign": "D7XY", "grossTonnage": 9940})
        self.assertEqual((upd["callSign"], upd["grossTonnage"]), ("D7XY", 9940.0))

    def test_bad_gross_tonnage_is_rejected(self) -> None:
        with self.assertRaises(AppError):
            cmd.create_vessel(InMemoryAppRepository(), {"name": "X", "grossTonnage": "many"})


if __name__ == "__main__":
    unittest.main()
