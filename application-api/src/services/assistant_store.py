"""AI assistant conversation store: audit log (90-day TTL) + per-user in-flight lock.

One DynamoDB table (``ASSISTANT_TABLE``; string keys ``pk``/``sk``; TTL attribute ``ttl``):

    pk=conv#<conversationId>  sk=<ISO time>#<requestId>   one answered turn (audit record)
    pk=lock#<sub>             sk=lock                     in-flight answer lock

The audit log doubles as conversation history, so the browser never sends prior
turns (they cannot be forged). Without the env var an in-memory store is used.
"""
from __future__ import annotations

import os

TURN_TTL_SEC = 90 * 24 * 3600
LOCK_SEC = 180  # longer than the assistant Lambda timeout, so a crashed run self-expires


class _Memory:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict] = {}

    def query(self, pk: str) -> list[dict]:
        return [v for (p, _), v in sorted(self.items.items()) if p == pk]

    def put(self, item: dict) -> None:
        self.items[(item["pk"], item["sk"])] = item

    def lock(self, pk: str, now: int, until: int) -> bool:
        cur = self.items.get((pk, "lock"))
        if cur and cur["expiresAt"] > now:
            return False
        self.items[(pk, "lock")] = {"pk": pk, "sk": "lock", "expiresAt": until}
        return True

    def delete(self, pk: str, sk: str) -> None:
        self.items.pop((pk, sk), None)


class _Dynamo:
    def __init__(self, name: str) -> None:
        import boto3

        self.table = boto3.resource("dynamodb").Table(name)

    def query(self, pk: str) -> list[dict]:
        from boto3.dynamodb.conditions import Key

        items: list[dict] = []
        kwargs = {"KeyConditionExpression": Key("pk").eq(pk)}
        while True:
            resp = self.table.query(**kwargs)
            items.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                return items
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def put(self, item: dict) -> None:
        self.table.put_item(Item=item)

    def lock(self, pk: str, now: int, until: int) -> bool:
        from botocore.exceptions import ClientError

        try:
            self.table.put_item(
                Item={"pk": pk, "sk": "lock", "expiresAt": until, "ttl": until},
                ConditionExpression="attribute_not_exists(pk) OR expiresAt < :now",
                ExpressionAttributeValues={":now": now},
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def delete(self, pk: str, sk: str) -> None:
        self.table.delete_item(Key={"pk": pk, "sk": sk})


_store = None


def store():
    global _store
    if _store is None:
        name = os.environ.get("ASSISTANT_TABLE", "")
        _store = _Dynamo(name) if name else _Memory()
    return _store


def history(conversation_id: str) -> list[dict]:
    """Answered turns of a conversation, oldest first."""
    return store().query(f"conv#{conversation_id}")


def save_turn(record: dict) -> None:
    store().put({"pk": f"conv#{record['conversationId']}", "sk": f"{record['createdAt']}#{record['requestId']}", **record})


def try_lock(sub: str, now: int) -> bool:
    return store().lock(f"lock#{sub}", now, now + LOCK_SEC)


def unlock(sub: str) -> None:
    store().delete(f"lock#{sub}", "lock")
