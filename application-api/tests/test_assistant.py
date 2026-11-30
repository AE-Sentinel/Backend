from __future__ import annotations

import dataclasses
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-2")
os.environ.pop("ASSISTANT_TABLE", None)  # in-memory store
os.environ.pop("KNOWLEDGE_BASE_ID", None)

from common.errors import AppError  # noqa: E402
from handlers import rest_api, websocket  # noqa: E402
from models.records import SnapbackZone  # noqa: E402
from repositories import app_repository  # noqa: E402
from repositories.app_repository import InMemoryAppRepository  # noqa: E402
from services import assistant_service as svc  # noqa: E402
from services import assistant_store  # noqa: E402
from services.assistant_tools import TOOLS, run_tool  # noqa: E402

CID = "conv-0001-abcd"


def _body(rid: str = "req-0001-abcd", cid: str = CID, message: str = "지금 위험한 계류삭이 있나요?") -> dict:
    return {"conversationId": cid, "requestId": rid, "connectionId": "AbC123=", "message": message}


def _fresh_store() -> None:
    assistant_store._store = assistant_store._Memory()


class ValidateSubmitTest(unittest.TestCase):
    def setUp(self) -> None:
        _fresh_store()
        # handlers call get_repository(); a local .env with table names would otherwise pick DynamoDB
        patcher = patch.object(app_repository, "_repository", InMemoryAppRepository())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_validate_rejects_bad_input(self) -> None:
        for bad in (
            {**_body(), "conversationId": "x"},
            {**_body(), "requestId": "../../etc"},
            {**_body(), "connectionId": ""},
            {**_body(), "message": "   "},
            {**_body(), "message": "가" * (svc.MAX_MESSAGE_CHARS + 1)},
        ):
            with self.assertRaises(AppError):
                svc.validate(bad)
        self.assertEqual(svc.validate(_body())["message"], "지금 위험한 계류삭이 있나요?")

    def test_submit_auth_lock_owner_limit(self) -> None:
        calls: list[dict] = []
        with self.assertRaises(AppError) as ctx:
            svc.submit(_body(), None, invoke=calls.append)
        self.assertEqual(ctx.exception.status_code, 401)

        out = svc.submit(_body(), "user-a", invoke=calls.append, clock=lambda: 1000)
        self.assertEqual(out["status"], "accepted")
        self.assertEqual(calls[0]["sub"], "user-a")

        with self.assertRaises(AppError) as ctx:  # one answer in flight per user
            svc.submit(_body("req-0002-abcd"), "user-a", invoke=calls.append, clock=lambda: 1001)
        self.assertEqual(ctx.exception.status_code, 409)
        # the lock self-expires after LOCK_SEC even if the worker crashed
        svc.submit(_body("req-0003-abcd"), "user-a", invoke=calls.append, clock=lambda: 1000 + assistant_store.LOCK_SEC + 1)

        assistant_store.save_turn({"conversationId": CID, "requestId": "r1", "createdAt": "t1", "sub": "user-a", "question": "q", "answer": "a"})
        assistant_store.unlock("user-b")
        with self.assertRaises(AppError) as ctx:  # someone else's conversation
            svc.submit(_body("req-0004-abcd"), "user-b", invoke=calls.append)
        self.assertEqual(ctx.exception.status_code, 403)

        for i in range(svc.MAX_TURNS):
            assistant_store.save_turn({"conversationId": "conv-full-0001", "requestId": f"r{i}", "createdAt": f"t{i:02d}", "sub": "user-c", "question": "q", "answer": "a"})
        with self.assertRaises(AppError) as ctx:
            svc.submit(_body("req-0005-abcd", "conv-full-0001"), "user-c", invoke=calls.append)
        self.assertEqual(ctx.exception.status_code, 429)

    def test_failed_invoke_releases_lock(self) -> None:
        def boom(payload: dict) -> None:
            raise RuntimeError("lambda down")

        with self.assertRaises(RuntimeError):
            svc.submit(_body(), "user-a", invoke=boom, clock=lambda: 1000)
        svc.submit(_body("req-0006-abcd"), "user-a", invoke=lambda p: None, clock=lambda: 1001)

    def test_rest_route_takes_sub_from_jwt_claims(self) -> None:
        sent: list[dict] = []
        with patch.object(svc, "_invoke_async", sent.append):
            ok = rest_api.handler({
                "rawPath": "/v1/assistant/messages",
                "requestContext": {"http": {"method": "POST"}, "authorizer": {"jwt": {"claims": {"sub": "sub-123"}}}},
                "body": json.dumps(_body()),
            })
            anon = rest_api.handler({
                "rawPath": "/v1/assistant/messages",
                "requestContext": {"http": {"method": "POST"}},
                "body": json.dumps(_body("req-0007-abcd", "conv-0002-abcd")),
            })
        self.assertEqual(ok["statusCode"], 201)
        self.assertEqual(sent[0]["sub"], "sub-123")
        self.assertEqual(anon["statusCode"], 401)


# --- fake Anthropic streaming client ----------------------------------------------------------
def _block(**kw):
    return SimpleNamespace(**kw)


def _final(stop: str, content: list, inp: int = 100, out: int = 20):
    usage = SimpleNamespace(input_tokens=inp, output_tokens=out, cache_read_input_tokens=50, cache_creation_input_tokens=0)
    return SimpleNamespace(stop_reason=stop, content=content, usage=usage, model="global.anthropic.claude-opus-4-6-v1")


class _Stream:
    """Iterates SDK-like events: a str item is a text delta, ("thinking", str) a thinking delta."""

    def __init__(self, texts: list, final) -> None:
        self._items, self._final = texts, final

    def __iter__(self):
        for item in self._items:
            if isinstance(item, tuple):
                yield SimpleNamespace(type="thinking", thinking=item[1])
            else:
                yield SimpleNamespace(type="text", text=item)
            yield SimpleNamespace(type="content_block_delta")  # the SDK also yields the raw event

    def __enter__(self):
        return self

    def __exit__(self, *a) -> None:
        return None

    def get_final_message(self):
        return self._final


class _Client:
    def __init__(self, turns: list[tuple[list[str], object]]) -> None:
        self.turns, self.requests = list(turns), []
        self.messages = SimpleNamespace(stream=self._stream)

    def _stream(self, **kwargs):
        self.requests.append(kwargs)
        texts, final = self.turns.pop(0)
        return _Stream(texts, final)


class RunTest(unittest.TestCase):
    def setUp(self) -> None:
        _fresh_store()
        self.repo = InMemoryAppRepository()
        self.frames: list[dict] = []
        self.push = lambda ids, msg: self.frames.append({**msg, "_to": ids})
        self.event = {**svc.validate(_body()), "sub": "user-a"}
        assistant_store.try_lock("user-a", 0)

    def test_tool_loop_streams_frames_and_writes_audit(self) -> None:
        client = _Client([
            ([], _final("tool_use", [_block(type="tool_use", id="tu1", name="get_lines", input={"vessel_id": None, "line_id": None})])),
            (["현재 위험 계류삭은 ", "없습니다. 기준 시각은 ", "도구 결과를 따릅니다." * 5], _final("end_turn", [_block(type="text", text="...")])),
        ])
        svc.run(self.event, client=client, repo=self.repo, push=self.push, clock=lambda: 1000)

        kinds = [f["type"] for f in self.frames]
        self.assertEqual(kinds[0], "assistant.start")
        self.assertEqual(kinds[1], "assistant.progress")
        self.assertEqual(self.frames[1]["label"], "계류삭 상태 조회 중")
        self.assertIn("assistant.delta", kinds)
        self.assertEqual(kinds[-1], "assistant.done")
        for f in self.frames:  # frame schema
            self.assertEqual(f["_to"], ["AbC123="])
            self.assertTrue({"type", "requestId", "conversationId", "sentAt"} <= set(f))
        done = self.frames[-1]
        self.assertTrue(done["answer"].startswith("현재 위험 계류삭은 없습니다."))
        self.assertEqual("".join(f["text"] for f in self.frames if f["type"] == "assistant.delta"), done["answer"])

        # second request carries the assistant tool_use turn and one user message with the result
        second = client.requests[1]["messages"]
        self.assertEqual(second[-1]["role"], "user")
        self.assertEqual(second[-1]["content"][0]["tool_use_id"], "tu1")
        self.assertEqual(client.requests[0]["output_config"], {"effort": svc.EFFORT})
        self.assertNotIn("tool_choice", client.requests[0])

        (rec,) = assistant_store.history(CID)
        self.assertEqual(rec["sub"], "user-a")
        self.assertEqual(rec["stopReason"], "end_turn")
        self.assertEqual(rec["tools"][0]["name"], "get_lines")
        self.assertEqual(rec["usage"]["input"], 200)
        self.assertEqual(rec["ttl"], 1000 + assistant_store.TURN_TTL_SEC)
        self.assertNotIn("email", json.dumps(rec, ensure_ascii=False))
        self.assertTrue(assistant_store.try_lock("user-a", 1))  # released

    def test_thinking_streams_as_frames_but_stays_out_of_the_audit(self) -> None:
        long = "해양 실측과 위험 반경을 동시에 확인해야 합니다. " * 3  # > DELTA_FLUSH_CHARS: flushed in chunks
        client = _Client([
            ([("thinking", long[i:i + 10]) for i in range(0, len(long), 10)], _final("tool_use", [_block(type="tool_use", id="tu1", name="get_lines", input={"vessel_id": None, "line_id": None})])),
            ([("thinking", "결과를 정리합니다."), "위험 계류삭은 없습니다."], _final("end_turn", [_block(type="text", text="...")])),
        ])
        svc.run(self.event, client=client, repo=self.repo, push=self.push, clock=lambda: 1000)

        kinds = [f["type"] for f in self.frames]
        thinking = [f["text"] for f in self.frames if f["type"] == "assistant.thinking"]
        self.assertEqual("".join(thinking), long + "결과를 정리합니다.")
        self.assertGreater(len(thinking), 2)  # chunked, not one blob
        self.assertLessEqual(len(thinking), len(long) // svc.DELTA_FLUSH_CHARS + 2)  # not one frame per raw delta
        self.assertLess(kinds.index("assistant.thinking"), kinds.index("assistant.progress"))
        # the second turn's thinking is flushed before its first text delta
        self.assertEqual(kinds[kinds.index("assistant.delta") - 1], "assistant.thinking")
        (rec,) = assistant_store.history(CID)
        self.assertNotIn("결과를 정리", json.dumps(rec, ensure_ascii=False))
        self.assertEqual(rec["answer"], "위험 계류삭은 없습니다.")

    def test_refusal_does_not_run_tools_and_history_is_replayed(self) -> None:
        assistant_store.save_turn({"conversationId": CID, "requestId": "r0", "createdAt": "2026", "sub": "user-a", "question": "이전 질문", "answer": "이전 답"})
        client = _Client([([], _final("refusal", [_block(type="tool_use", id="tu1", name="get_lines", input={})]))])
        svc.run(self.event, client=client, repo=self.repo, push=self.push)
        msgs = client.requests[0]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertEqual(self.frames[-1]["stopReason"], "refusal")
        self.assertIsNotNone(self.frames[-1]["notice"])
        self.assertNotIn("assistant.progress", [f["type"] for f in self.frames])

    def test_tool_iteration_cap(self) -> None:
        loop = ([], _final("tool_use", [_block(type="tool_use", id="t", name="get_vessels", input={})]))
        client = _Client([loop] * (svc.MAX_TOOL_ITERATIONS + 1))
        svc.run(self.event, client=client, repo=self.repo, push=self.push)
        self.assertEqual(len(client.requests), svc.MAX_TOOL_ITERATIONS + 1)
        self.assertEqual(self.frames[-1]["stopReason"], "tool_limit")

    def test_failure_becomes_error_frame_and_unlocks(self) -> None:
        class Broken:
            messages = SimpleNamespace(stream=lambda **k: (_ for _ in ()).throw(RuntimeError("bedrock 403")))

        out = svc.run(self.event, client=Broken(), repo=self.repo, push=self.push)
        self.assertEqual(out["stopReason"], "error")
        self.assertEqual(self.frames[-1]["type"], "assistant.error")
        self.assertEqual(assistant_store.history(CID)[0]["stopReason"], "error")
        self.assertTrue(assistant_store.try_lock("user-a", 1))


class ToolsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InMemoryAppRepository()

    def test_schemas_are_strict(self) -> None:
        for t in TOOLS:
            self.assertTrue(t["strict"])
            schema = t["input_schema"]
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(sorted(schema["required"]), sorted(schema["properties"]))
        self.assertIn("cache_control", TOOLS[-1])

    def test_each_tool_runs_read_only(self) -> None:
        line = self.repo.list_lines()[0]
        danger = dataclasses.replace(
            line, riskLevel="DANGER", riskScore=0.91, vesselId="V-1", sensorMode="VIRTUAL",
            snapbackZone=SnapbackZone(radiusMeters=120, polygon=[]),
        )
        self.repo.upsert_line_status(danger)

        content, summary, err = run_tool("get_lines", {"vessel_id": None, "line_id": line.lineId}, self.repo)
        self.assertFalse(err)
        self.assertEqual(json.loads(content)["lines"][0]["riskLevel"], "DANGER")

        zones = json.loads(run_tool("get_danger_zones", {}, self.repo)[0])["dangerZones"]
        self.assertEqual(zones[0]["radiusMeters"], 80.0)  # clamped like the dashboard ring

        events = json.loads(run_tool("get_recent_events", {"line_id": None, "risk_level": None, "limit": 99}, self.repo)[0])
        self.assertLessEqual(len(events["events"]), 20)
        self.assertNotIn("handledBy", json.dumps(events))

        self.assertTrue(run_tool("get_event", {"event_id": "nope"}, self.repo)[2])  # 404 -> error result, no raise
        self.assertFalse(run_tool("get_vessels", {}, self.repo)[2])
        with patch("services.marine_service.marine_context", return_value={"observedAt": "2026-11-24T01:20:00+09:00"}):
            self.assertIn("observedAt", run_tool("get_marine_conditions", {}, self.repo)[0])
        self.assertIn("error", json.loads(run_tool("search_manual", {"query": "스냅백"}, self.repo)[0]))
        self.assertTrue(run_tool("delete_everything", {}, self.repo)[2])


class WhoamiTest(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch.object(app_repository, "_repository", InMemoryAppRepository())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_whoami_replies_with_connection_id(self) -> None:
        sent = []
        with patch("clients.websocket_client.broadcast", lambda ids, msg: sent.append((ids, msg))):
            websocket.handler({"requestContext": {"routeKey": "whoami", "connectionId": "c-1"}})
        self.assertEqual(sent, [(["c-1"], {"type": "ws.hello", "connectionId": "c-1"})])


if __name__ == "__main__":
    unittest.main()
