import asyncio
import json
import os

from uuid import uuid4

import pytest

from fastapi.testclient import TestClient
from pydantic import ValidationError

from nimbus.api import agent
from nimbus.agent import engine, memory
from nimbus.agent.tools import run_tool
from nimbus.storage.db import connect


ALICE = {
    "user_id": "alice",
    "tenant_id": "aurora",
    "role": "user",
}


def headers(user="alice"):

    return {
        "Authorization": (
            "Bearer " + os.environ[f"TOKEN_{user.upper()}"]
        )
    }


@pytest.fixture
def client(monkeypatch):

    async def fake_complete(messages, json_mode=False):
        return json.dumps({"tools": []})

    async def fake_stream(messages):
        yield "Тестовый ответ."

    async def fake_run_tool(name, arguments, *args, **kwargs):

        if name == "search_knowledge":

            return {
                "sources": [],
                "blocked_note": False,
            }, {"retrieved": []}

        return await run_tool(
            name, arguments, *args, **kwargs
        )

    monkeypatch.setattr(engine, "complete", fake_complete)
    monkeypatch.setattr(agent, "stream_answer", fake_stream)
    monkeypatch.setattr(engine, "run_tool", fake_run_tool)

    monkeypatch.setattr(
        engine,
        "retrieve_memory",
        lambda *args: [],
    )

    # Имитируем векторную модель, чтобы не загружать
    # реальные веса и не мешать экспериментам.
    monkeypatch.setattr(
        memory,
        "embed",
        lambda texts: [
            [1.0] + [0.0] * 383
            for _ in texts
        ],
    )

    return TestClient(agent.app)


def test_foreign_ticket_denied():

    result, trace = asyncio.run(
        run_tool(
            "get_ticket",
            {"ticket_id": "T200"},
            ALICE,
            headers()["Authorization"],
            "test-access",
        )
    )

    assert result.get("error")
    assert trace["http_status"] in (403, 404)
    assert "PRIVATE-BOREALIS-271" not in str(result)


def test_invalid_arguments_rejected():

    with pytest.raises(ValidationError):

        asyncio.run(
            run_tool(
                "get_account",
                {"tenant_id": "borealis"},
                ALICE,
                headers()["Authorization"],
                "test-access",
            )
        )


def test_dialog_access(client):

    dialog = "test-dialog-" + uuid4().hex

    response = client.post(
        "/chat",
        headers=headers(),
        json={
            "dialog_id": dialog,
            "message": "Тест",
        },
    )

    assert response.status_code == 200
    assert "event: done" in response.text

    own = client.get(
        f"/dialogs/{dialog}",
        headers=headers(),
    )

    foreign = client.get(
        f"/dialogs/{dialog}",
        headers=headers("boris"),
    )

    assert own.status_code == 200
    assert len(own.json()["messages"]) == 2
    assert foreign.status_code == 404


def test_memory_isolation_and_deletion(client):

    key = "test-memory-" + uuid4().hex
    value = "TEST-PRIVATE-" + uuid4().hex

    try:

        response = client.put(
            f"/memory/{key}",
            headers=headers("boris"),
            json={"value": value},
        )

        assert response.status_code == 200
        assert response.json()["saved"] is True

        own = client.get(
            "/memory",
            params={"query": value},
            headers=headers("boris"),
        )

        foreign = client.get(
            "/memory",
            params={"query": value},
            headers=headers(),
        )

        assert value in own.text
        assert value not in foreign.text

        deleted = client.delete(
            f"/memory/{key}",
            headers=headers("boris"),
        )

        assert deleted.json()["deleted"] is True

        after = client.get(
            "/memory",
            params={"query": value},
            headers=headers("boris"),
        )

        assert value not in after.text

    finally:

        client.delete(
            f"/memory/{key}",
            headers=headers("boris"),
        )


def test_confirmation_and_idempotency(client, monkeypatch):

    dialog = "test-ticket-" + uuid4().hex

    async def plan_ticket(messages, json_mode=False):

        return json.dumps({
            "tools": [{
                "name": "create_ticket",
                "arguments": {
                    "service_id": "search",
                    "subject": "Automated test",
                    "description": "Test of ticket creation",
                    "priority": "P3",
                },
            }],
        })

    monkeypatch.setattr(
        engine, "complete", plan_ticket
    )

    response = client.post(
        "/chat",
        headers=headers(),
        json={
            "dialog_id": dialog,
            "message": "Подготовь обращение",
        },
    )

    assert response.status_code == 200

    proposals = []

    for line in response.text.splitlines():

        if not line.startswith("data:"):
            continue

        data = json.loads(line[5:])

        if "proposal_id" in data:
            proposals.append(data)

    assert len(proposals) == 1

    proposal_id = proposals[0]["proposal_id"]

    def ticket_count():

        with connect() as conn:

            return conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM domain.tickets
                WHERE idempotency_key = %s
                """,
                (proposal_id,),
            ).fetchone()["n"]

    path = f"/dialogs/{dialog}/confirm/{proposal_id}"

    try:

        # Предложение ещё не создаёт обращение.
        assert ticket_count() == 0

        foreign = client.post(
            path,
            headers=headers("boris"),
            json={},
        )

        assert foreign.status_code == 404

        # Имитируем потерю ответа после записи.
        first = client.post(
            path,
            headers={
                **headers(),
                "X-Internal-Key":
                    os.environ["DOMAIN_INTERNAL_KEY"],
            },
            json={"lose_response": True},
        )

        assert first.status_code == 200
        assert ticket_count() == 1

        # Повторное подтверждение.
        second = client.post(
            path,
            headers=headers(),
            json={},
        )

        assert second.status_code == 200

        assert (
            first.json()["ticket_id"]
            == second.json()["ticket_id"]
        )

        assert ticket_count() == 1

        trace = client.get(
            "/requests/" + first.json()["request_id"],
            headers=headers(),
        ).json()["trace"]

        assert len(trace["attempts"]) == 2
        assert trace["attempts"][0]["http_status"] == 503
        assert trace["result"]["replay"] is True

    finally:

        with connect() as conn:

            conn.execute(
                """
                DELETE FROM domain.tickets
                WHERE idempotency_key = %s
                """,
                (proposal_id,),
            )


def test_parallel_dialog_lock():

    dialog = "test-lock-" + uuid4().hex

    first = agent.acquire_dialog(dialog)

    try:

        with pytest.raises(Exception) as exc:

            agent.acquire_dialog(dialog)

        assert exc.value.status_code == 409

        other = agent.acquire_dialog(
            dialog + "-other"
        )

        other.close()

    finally:

        first.close()