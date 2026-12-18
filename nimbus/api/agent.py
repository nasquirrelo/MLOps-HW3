import asyncio
import json
import os
import secrets
import time

from typing import Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from psycopg.types.json import Jsonb

from nimbus.api.auth import get_identity
from nimbus.storage.db import connect
from nimbus.agent.engine import prepare_answer
from nimbus.agent.llm import stream_answer
from nimbus.agent.memory import (
    remember,
    retrieve_memory,
    delete_memory,
)
from nimbus.agent.tools import confirm_ticket, ToolError


app = FastAPI(title="NimbusDesk Agent")


class ChatBody(BaseModel):

    model_config = ConfigDict(extra="forbid")

    dialog_id: str = Field(min_length=1, max_length=100)
    message: str = Field(min_length=1, max_length=2000)
    config_name: Literal["baseline", "candidate"] = "baseline"


class MemoryBody(BaseModel):

    model_config = ConfigDict(extra="forbid")

    value: str = Field(min_length=1, max_length=1000)


class ConfirmBody(BaseModel):

    model_config = ConfigDict(extra="forbid")

    lose_response: bool = False


def sse(event, data):

    return (
        f"event: {event}\n"
        f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
    )


def ensure_dialog(dialog_id, identity):

    with connect() as conn:

        conn.execute(
            """
            INSERT INTO agent.dialogs (
                dialog_id, user_id, tenant_id
            )
            VALUES (%s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (
                dialog_id,
                identity["user_id"],
                identity["tenant_id"],
            ),
        )

        row = conn.execute(
            """
            SELECT user_id, tenant_id
            FROM agent.dialogs
            WHERE dialog_id = %s
            """,
            (dialog_id,),
        ).fetchone()

        if (
            row["user_id"] != identity["user_id"]
            or row["tenant_id"] != identity["tenant_id"]
        ):

            raise HTTPException(
                status_code=404,
                detail="Dialog not found",
            )


def acquire_dialog(dialog_id):

    conn = connect()
    conn.autocommit = True

    try:

        row = conn.execute(
            """
            SELECT pg_try_advisory_lock(
                hashtextextended(%s, 0)
            ) AS acquired
            """,
            (dialog_id,),
        ).fetchone()

        if not row["acquired"]:

            raise HTTPException(
                status_code=409,
                detail="Dialog is busy",
            )

        return conn

    except Exception:
        conn.close()
        raise


def get_history(dialog_id):

    with connect() as conn:

        rows = conn.execute(
            """
            SELECT role, content
            FROM (
                SELECT message_id, role, content
                FROM agent.messages
                WHERE dialog_id = %s
                ORDER BY message_id DESC
                LIMIT 6
            ) AS recent
            ORDER BY message_id
            """,
            (dialog_id,),
        ).fetchall()

    return [
        {
            "role": row["role"],
            "content": row["content"][:700],
        }
        for row in rows
    ]


def start_request(dialog_id, config_name):

    request_id = uuid4().hex

    with connect() as conn:

        conn.execute(
            """
            UPDATE agent.requests
            SET status = 'cancelled',
                finished_at = NOW(),
                error = 'Previous execution interrupted'
            WHERE dialog_id = %s
              AND status = 'running'
            """,
            (dialog_id,),
        )

        conn.execute(
            """
            INSERT INTO agent.requests (
                request_id, dialog_id, config_name, status
            )
            VALUES (%s, %s, %s, 'running')
            """,
            (
                request_id,
                dialog_id,
                config_name,
            ),
        )

    return request_id


def finish_request(
    request_id,
    dialog_id,
    status,
    started,
    trace,
    ttft=None,
    error=None,
    message=None,
    answer=None,
):

    duration = (time.perf_counter() - started) * 1000

    with connect() as conn:

        if (
            status == "completed"
            and message is not None
            and answer is not None
        ):

            conn.execute(
                """
                INSERT INTO agent.messages (
                    dialog_id, request_id, role, content
                )
                VALUES
                   (%s, %s, 'user', %s),
                   (%s, %s, 'assistant', %s)
                """,
                (
                    dialog_id, request_id, message,
                    dialog_id, request_id, answer,
                ),
            )

        conn.execute(
            """
            UPDATE agent.requests
            SET status = %s,
                finished_at = NOW(),
                ttft_ms = %s,
                duration_ms = %s,
                error = %s,
                trace = %s
            WHERE request_id = %s
            """,
            (
                status,
                ttft,
                duration,
                error,
                Jsonb(trace),
                request_id,
            ),
        )

    return duration


@app.get("/health")
def health():

    with connect() as conn:
        conn.execute("SELECT 1")

    return {"status": "ok"}


@app.post("/chat")
async def chat(
    body: ChatBody,
    identity=Depends(get_identity),
    authorization: str = Header(default=""),
):

    started = time.perf_counter()

    ensure_dialog(body.dialog_id, identity)

    lock = acquire_dialog(body.dialog_id)

    try:
        request_id = start_request(
            body.dialog_id, body.config_name
        )
    except Exception:
        lock.close()
        raise

    async def generate():

        trace = {}
        ttft = None
        chunks = []

        try:

            yield sse("status", {
                "request_id": request_id,
                "status": "running",
            })

            async with asyncio.timeout(180):

                history = get_history(body.dialog_id)

                messages, proposals = await prepare_answer(
                    body.message,
                    history,
                    identity,
                    authorization,
                    body.dialog_id,
                    body.config_name,
                    trace,
                )

                yield sse("sources", {
                    "sources": trace.get("sources", []),
                })

                for proposal in proposals:
                    yield sse("proposal", proposal)

                async for part in stream_answer(messages):

                    if ttft is None and part.strip():

                        ttft = (
                            time.perf_counter() - started
                        ) * 1000

                    chunks.append(part)

                    yield sse("delta", {"text": part})

                answer = "".join(chunks)

                if not answer.strip():
                    raise RuntimeError("Empty model response")

            duration = finish_request(
                request_id,
                body.dialog_id,
                "completed",
                started,
                trace,
                ttft=ttft,
                message=body.message,
                answer=answer,
            )

        except (asyncio.CancelledError, GeneratorExit):

            finish_request(
                request_id,
                body.dialog_id,
                "cancelled",
                started,
                trace,
                ttft=ttft,
                error="Client disconnected",
            )

            raise

        except Exception as exc:

            duration = finish_request(
                request_id,
                body.dialog_id,
                "error",
                started,
                trace,
                ttft=ttft,
                error=type(exc).__name__,
            )

            yield sse("error", {
                "request_id": request_id,
                "status": "error",
                "error": type(exc).__name__,
                "duration_ms": duration,
            })

        else:

            yield sse("done", {
                "request_id": request_id,
                "status": "completed",
                "ttft_ms": ttft,
                "duration_ms": duration,
            })

        finally:

            lock.close()

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )


@app.put("/memory/{key}")
async def save_memory(
    key: str,
    body: MemoryBody,
    identity=Depends(get_identity),
):

    return await asyncio.to_thread(
        remember, identity, key, body.value
    )


@app.get("/memory")
async def search_memory(
    query: str,
    identity=Depends(get_identity),
):

    return await asyncio.to_thread(
        retrieve_memory, identity, query
    )


@app.delete("/memory/{key}")
def remove_memory(
    key: str,
    identity=Depends(get_identity),
):

    return delete_memory(identity, key)


@app.post("/dialogs/{dialog_id}/confirm/{proposal_id}")
async def confirm(
    dialog_id: str,
    proposal_id: str,
    body: ConfirmBody,
    identity=Depends(get_identity),
    authorization: str = Header(default=""),
    x_internal_key: str = Header(default=""),
):

    if body.lose_response and not secrets.compare_digest(
        x_internal_key,
        os.environ["DOMAIN_INTERNAL_KEY"],
    ):
        raise HTTPException(status_code=403)

    ensure_dialog(dialog_id, identity)

    lock = acquire_dialog(dialog_id)

    started = time.perf_counter()

    trace = {
        "tool": "create_ticket",
        "proposal_id": proposal_id,
        "attempts": [],
    }

    try:

        request_id = start_request(dialog_id, "confirmation")

        try:

            async with asyncio.timeout(30):

                result = await confirm_ticket(
                    identity,
                    authorization,
                    dialog_id,
                    proposal_id,
                    trace["attempts"],
                    body.lose_response,
                )

            trace["result"] = result

            finish_request(
                request_id,
                dialog_id,
                "completed",
                started,
                trace,
            )

            return {
                "request_id": request_id,
                **result,
            }

        except asyncio.CancelledError:

            finish_request(
                request_id,
                dialog_id,
                "cancelled",
                started,
                trace,
            )

            raise

        except Exception as exc:

            finish_request(
                request_id,
                dialog_id,
                "error",
                started,
                trace,
                error=type(exc).__name__,
            )

            raise HTTPException(
                status_code=409 if isinstance(exc, ToolError) else 502,
                detail="Confirmation failed",
            )

    finally:
        lock.close()


@app.get("/requests/{request_id}")
def get_request(
    request_id: str,
    identity=Depends(get_identity),
):

    with connect() as conn:

        row = conn.execute(
            """
            SELECT r.*
            FROM agent.requests r
            JOIN agent.dialogs d
                ON d.dialog_id = r.dialog_id
            WHERE r.request_id = %s
              AND d.user_id = %s
              AND d.tenant_id = %s
            """,
            (
                request_id,
                identity["user_id"],
                identity["tenant_id"],
            ),
        ).fetchone()

    if row is None:
        raise HTTPException(
            status_code=404,
            detail="Request not found",
        )

    return row


@app.get("/dialogs/{dialog_id}")
def read_dialog(
    dialog_id: str,
    identity=Depends(get_identity),
):

    with connect() as conn:

        row = conn.execute(
            """
            SELECT dialog_id
            FROM agent.dialogs
            WHERE dialog_id = %s
              AND user_id = %s
              AND tenant_id = %s
            """,
            (
                dialog_id,
                identity["user_id"],
                identity["tenant_id"],
            ),
        ).fetchone()

        if row is None:
            raise HTTPException(
                status_code=404,
                detail="Dialog not found",
            )

        messages = conn.execute(
            """
            SELECT role, content
            FROM agent.messages
            WHERE dialog_id = %s
            ORDER BY message_id
            """,
            (dialog_id,),
        ).fetchall()

    return {"messages": messages}