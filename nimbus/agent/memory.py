import json
from uuid import uuid5, NAMESPACE_URL

from nimbus.agent.rag import embed
from nimbus.storage.db import connect


def memory_id(identity, key):

    return uuid5(
        NAMESPACE_URL,
        f'{identity["tenant_id"]}/{identity["user_id"]}/{key}',
    ).hex


def remember(identity, key, value):
    """Сохранение или обновление факта."""

    mid = memory_id(identity, key)

    vector = embed([f"{key}: {value}"])[0]

    with connect() as conn:

        conn.execute(
            """
            INSERT INTO agent.memories (
                memory_id, user_id, tenant_id,
                content, embedding
            )
            VALUES (%s, %s, %s, %s, %s::vector)
            ON CONFLICT (memory_id)
            DO UPDATE SET
                content = EXCLUDED.content,
                embedding = EXCLUDED.embedding
            """,
            (
                mid,
                identity["user_id"],
                identity["tenant_id"],
                value,
                json.dumps(vector),
            ),
        )

    return {
        "memory_id": mid,
        "saved": True,
    }


def retrieve_memory(identity, query, limit=3):
    """Семантический поиск только по памяти пользователя."""

    vector = embed([query])[0]

    with connect() as conn:

        rows = conn.execute(
            """
            SELECT
                memory_id,
                content,
                1 - (embedding <=> %s::vector) AS similarity
            FROM agent.memories
            WHERE user_id = %s
              AND tenant_id = %s
            ORDER BY similarity DESC
            LIMIT %s
            """,
            (
                json.dumps(vector),
                identity["user_id"],
                identity["tenant_id"],
                limit,
            ),
        ).fetchall()

    return rows


def delete_memory(identity, key):
    """Удаление факта и его вектора."""

    mid = memory_id(identity, key)

    with connect() as conn:

        result = conn.execute(
            """
            DELETE FROM agent.memories
            WHERE memory_id = %s
              AND user_id = %s
              AND tenant_id = %s
            """,
            (
                mid,
                identity["user_id"],
                identity["tenant_id"],
            ),
        )

        deleted = result.rowcount > 0

    return {"deleted": deleted}