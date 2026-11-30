"""Conversational AI guidance: Claude Opus 4.6 on Amazon Bedrock (global profile) with read-only tools.

Request path (REST Lambda, Cognito-authorised):  ``submit`` validates the question,
enforces limits, takes the per-user lock and async-invokes the assistant Lambda.
Answer path (assistant Lambda):  ``run`` streams the answer back to the caller's
WebSocket connection as ``assistant.*`` frames and writes the audit record.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from clients import websocket_client
from common.errors import AppError
from repositories.app_repository import get_repository
from services import assistant_store
from services.assistant_tools import PROGRESS_LABEL, TOOLS, run_tool

log = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))
# Claude 4.7+ quotas are 0 on this account (2026-11-24); Opus 4.6 has 3M TPM via the global profile.
MODEL_ID = os.environ.get("ASSISTANT_MODEL_ID", "global.anthropic.claude-opus-4-6-v1")
EFFORT = "medium"  # tool-grounded chat answers; Opus 4.6 effort levels: low/medium/high/max
MAX_TOKENS = 4096
MAX_TOOL_ITERATIONS = 6
MAX_TURNS = 20
MAX_MESSAGE_CHARS = 1000
DELTA_FLUSH_CHARS = 48

_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")
_CONN = re.compile(r"^[A-Za-z0-9_=-]{1,128}$")

UNAUTHORIZED = "UNAUTHORIZED"
ASSISTANT_FORBIDDEN = "ASSISTANT_FORBIDDEN"
ASSISTANT_BUSY = "ASSISTANT_BUSY"
ASSISTANT_TURN_LIMIT = "ASSISTANT_TURN_LIMIT"
ASSISTANT_UNAVAILABLE = "ASSISTANT_UNAVAILABLE"

SYSTEM_PROMPT = """당신은 부산항 계류삭(홋줄) 관제 시스템 AE-Sentinel의 관제 보조 AI입니다. 관제사의 질문에 한국어로 답합니다.

원칙:
- 계류삭 상태, 위험 점수, 이벤트, 선박, 해양 실측 등 모든 수치와 사실은 도구로 조회한 결과만 사용합니다. 기억이나 추정으로 수치를 만들지 않습니다.
- 수치를 말할 때는 그 데이터의 기준 시각(updatedAt, occurredAt, observedAt)을 함께 밝힙니다.
- 필요한 데이터가 없거나 도구가 오류를 반환하면 "확인할 수 없음"이라고 분명히 말하고 추측하지 않습니다.
- 대응 절차나 근거를 말할 때는 search_manual로 매뉴얼을 찾아 출처를 표시합니다. 매뉴얼에 없으면 일반 원칙임을 밝힙니다.
- 당신은 조회만 할 수 있습니다. 이벤트 확인, 작업 중지, 대피 지시 같은 조치는 관제사가 직접 결정하고 실행합니다. 안전 판단의 최종 책임은 관제사에게 있음을 필요할 때 상기시킵니다.
- 위험(DANGER) 상황이면 즉시 조치(스냅백 위험 반경 밖으로 인원 대피 등)를 먼저, 짧게 제시합니다.
- 답변은 간결하게 씁니다. 목록은 3~6개 항목 이내로 쓰고, 불필요한 인사나 반복은 생략합니다.
- 사고 과정(생각)도 한국어로 짧게 씁니다. 화면에 "사고 과정"으로 그대로 표시됩니다.
- 화면은 마크다운을 해석하지 않는 일반 텍스트입니다. 표, 굵게(**), 제목(#)을 쓰지 말고 짧은 문장과 "- " 목록만 씁니다."""

SYSTEM = [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}]


def _now_iso() -> str:
    return datetime.now(KST).isoformat(timespec="milliseconds")


# --------------------------------------------------------------------------- request path
def validate(body: dict) -> dict:
    conversation_id = str(body.get("conversationId") or "")
    request_id = str(body.get("requestId") or "")
    connection_id = str(body.get("connectionId") or "")
    message = str(body.get("message") or "").strip()
    if not _ID.match(conversation_id) or not _ID.match(request_id):
        raise AppError("VALIDATION_ERROR", "conversationId/requestId must be 8-64 chars [A-Za-z0-9-]")
    if not _CONN.match(connection_id):
        raise AppError("VALIDATION_ERROR", "connectionId is required (send {action: whoami} on the WebSocket first)")
    if not message or len(message) > MAX_MESSAGE_CHARS:
        raise AppError("VALIDATION_ERROR", f"message must be 1-{MAX_MESSAGE_CHARS} characters")
    return {"conversationId": conversation_id, "requestId": request_id, "connectionId": connection_id, "message": message}


def _invoke_async(payload: dict) -> None:
    name = os.environ.get("ASSISTANT_FUNCTION_NAME", "")
    if not name:
        raise AppError(ASSISTANT_UNAVAILABLE, "AI 대응 가이드가 설정되지 않았습니다.", 503)
    import boto3

    boto3.client("lambda").invoke(FunctionName=name, InvocationType="Event", Payload=json.dumps(payload).encode())


def submit(body: dict, sub: str | None, invoke: Callable[[dict], None] | None = None, clock=time.time) -> dict:
    """Accept a question: validate, check ownership and limits, lock, start the answer."""
    if not sub:
        raise AppError(UNAUTHORIZED, "로그인이 필요합니다.", 401)
    req = validate(body)
    turns = assistant_store.history(req["conversationId"])
    if turns and turns[0].get("sub") != sub:
        raise AppError(ASSISTANT_FORBIDDEN, "다른 사용자의 대화입니다.", 403)
    if len(turns) >= MAX_TURNS:
        raise AppError(ASSISTANT_TURN_LIMIT, f"대화당 최대 {MAX_TURNS}개 질문까지 가능합니다. 새 대화를 시작하십시오.", 429)
    if not assistant_store.try_lock(sub, int(clock())):
        raise AppError(ASSISTANT_BUSY, "이전 답변을 생성하고 있습니다. 완료 후 다시 질문하십시오.", 409)
    try:
        (invoke or _invoke_async)({**req, "sub": sub})
    except Exception:
        assistant_store.unlock(sub)
        raise
    return {"requestId": req["requestId"], "conversationId": req["conversationId"], "status": "accepted"}


# --------------------------------------------------------------------------- answer path
def _client():
    from anthropic import AnthropicBedrock

    # SDK pinned to 1.x: 2.x sends API version 2026-10-21, which Bedrock accepts only for Claude 4.7+.
    return AnthropicBedrock(aws_region=os.environ.get("AWS_REGION", "ap-northeast-2"), timeout=90.0)


def _history_messages(turns: list[dict]) -> list[dict]:
    messages: list[dict] = []
    for t in turns:
        if t.get("answer"):  # failed turns are left out so the history stays well-formed
            messages.append({"role": "user", "content": t["question"]})
            messages.append({"role": "assistant", "content": t["answer"]})
    return messages


def answer(client, messages: list[dict], send: Callable[..., None], repo) -> dict:
    """Run the streamed tool loop. Returns text, tool log, usage, stop reason and model."""
    text: list[str] = []
    tools: list[dict] = []
    usage = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
    stop_reason, model = None, MODEL_ID
    for iteration in range(MAX_TOOL_ITERATIONS + 1):
        with client.messages.stream(
            model=MODEL_ID,
            max_tokens=MAX_TOKENS,
            system=SYSTEM,
            tools=TOOLS,
            messages=messages,
            thinking={"type": "adaptive"},  # Opus 4.6: must be set explicitly
            output_config={"effort": EFFORT},
        ) as stream:
            buf = tbuf = ""
            # Opus 4.6 streams summarized thinking; it goes to the browser only (not the audit record).
            for ev in stream:
                if ev.type == "thinking":
                    tbuf += ev.thinking
                    if len(tbuf) >= DELTA_FLUSH_CHARS:
                        send("assistant.thinking", text=tbuf)
                        tbuf = ""
                    continue
                if tbuf and ev.type != "content_block_delta":  # raw deltas interleave with every thinking event
                    send("assistant.thinking", text=tbuf)
                    tbuf = ""
                if ev.type == "text":
                    buf += ev.text
                    if len(buf) >= DELTA_FLUSH_CHARS:
                        send("assistant.delta", text=buf)
                        text.append(buf)
                        buf = ""
            if tbuf:
                send("assistant.thinking", text=tbuf)
            if buf:
                send("assistant.delta", text=buf)
                text.append(buf)
            final = stream.get_final_message()
        model = final.model or model
        u = final.usage
        usage["input"] += u.input_tokens or 0
        usage["output"] += u.output_tokens or 0
        usage["cacheRead"] += getattr(u, "cache_read_input_tokens", 0) or 0
        usage["cacheWrite"] += getattr(u, "cache_creation_input_tokens", 0) or 0
        stop_reason = final.stop_reason

        if stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": final.content})
            continue
        # refusal / max_tokens can cut a tool_use mid-input: never execute that turn's tools
        if stop_reason != "tool_use":
            break
        if iteration == MAX_TOOL_ITERATIONS:
            stop_reason = "tool_limit"
            break
        messages.append({"role": "assistant", "content": final.content})
        results = []
        for block in final.content:
            if block.type != "tool_use":
                continue
            send("assistant.progress", tool=block.name, label=PROGRESS_LABEL.get(block.name, "데이터 조회 중"))
            content, summary, is_error = run_tool(block.name, dict(block.input or {}), repo)
            tools.append({"name": block.name, "input": json.dumps(block.input, ensure_ascii=False), "summary": summary})
            result = {"type": "tool_result", "tool_use_id": block.id, "content": content}
            if is_error:
                result["is_error"] = True
            results.append(result)
        messages.append({"role": "user", "content": results})  # all results in one message
    return {"text": "".join(text), "tools": tools, "usage": usage, "stopReason": stop_reason, "model": model}


def frame(kind: str, request_id: str, conversation_id: str, **data) -> dict:
    return {"type": kind, "requestId": request_id, "conversationId": conversation_id, "sentAt": _now_iso(), **data}


_STOP_NOTICE = {
    "refusal": "이 질문에는 답할 수 없습니다. 질문을 바꿔 다시 시도하십시오.",
    "max_tokens": "답변이 길어 중간에 끊겼습니다. 범위를 좁혀 다시 질문하십시오.",
    "tool_limit": "조회 횟수 한도(6회)에 도달해 답변을 마쳤습니다. 질문을 나눠 다시 시도하십시오.",
}


def run(event: dict, client=None, repo=None, push=websocket_client.broadcast, clock=time.time) -> dict:
    """Assistant Lambda body. Never raises: failures become an ``assistant.error`` frame."""
    rid, cid, conn, sub = event["requestId"], event["conversationId"], event["connectionId"], event["sub"]

    def send(kind: str, **data) -> None:
        push([conn], frame(kind, rid, cid, **data))

    record = {
        "conversationId": cid, "requestId": rid, "sub": sub, "createdAt": _now_iso(),
        "question": event["message"], "answer": "", "tools": [], "model": MODEL_ID,
        "usage": {}, "stopReason": None, "ttl": int(clock()) + assistant_store.TURN_TTL_SEC,
    }
    try:
        send("assistant.start")
        messages = _history_messages(assistant_store.history(cid)) + [{"role": "user", "content": event["message"]}]
        out = answer(client or _client(), messages, send, repo or get_repository())
        notice = _STOP_NOTICE.get(out["stopReason"] or "")
        record.update(answer=out["text"], tools=out["tools"], usage=out["usage"], stopReason=out["stopReason"], model=out["model"])
        send("assistant.done", answer=out["text"], stopReason=out["stopReason"], notice=notice)
    except Exception as exc:  # noqa: BLE001 - every failure must reach the browser
        log.exception("assistant answer failed")
        record["stopReason"] = "error"
        record["error"] = type(exc).__name__
        send("assistant.error", code=type(exc).__name__, message="답변을 생성하지 못했습니다. 잠시 후 다시 시도하십시오.")
    finally:
        try:
            assistant_store.save_turn(record)
        finally:
            assistant_store.unlock(sub)
    return {"requestId": rid, "stopReason": record["stopReason"]}
