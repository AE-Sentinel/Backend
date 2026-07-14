from __future__ import annotations

import unittest

from models.records import EventRecord
from repositories.app_repository import DynamoAppRepository, InMemoryAppRepository
from services import query_service


def event(event_id: str, risk: str) -> EventRecord:
    return EventRecord(
        eventId=event_id,
        traceId=f"trc-{event_id}",
        lineId="mooring-01",
        siteId="yard-a",
        berthId="berth-01",
        riskLevel=risk,
        riskScore=0.0,
        classProbabilities={"NORMAL": 1.0, "CAUTION": 0.0, "DANGER": 0.0},
        modelVersion="test",
        occurredAt=f"2026-07-14T09:00:0{event_id[-1]}.000Z",
        createdAt=f"2026-07-14T09:00:0{event_id[-1]}.000Z",
    )


class EventQueryTest(unittest.TestCase):
    def test_abnormal_filter_returns_only_actionable_events(self) -> None:
        repo = InMemoryAppRepository(seed=False)
        for item in (event("evt-1", "NORMAL"), event("evt-2", "CAUTION"), event("evt-3", "DANGER")):
            repo.put_event(item)

        result = query_service.list_events(repo, risk_level="ABNORMAL")

        self.assertEqual(["DANGER", "CAUTION"], [item["riskLevel"] for item in result])

    def test_dynamo_scan_helper_reads_every_page(self) -> None:
        class Table:
            def scan(self, **kwargs):
                if not kwargs:
                    return {"Items": [{"id": 1}], "LastEvaluatedKey": {"id": 1}}
                return {"Items": [{"id": 2}]}

        self.assertEqual([{"id": 1}, {"id": 2}], DynamoAppRepository._scan_all(Table()))


if __name__ == "__main__":
    unittest.main()
