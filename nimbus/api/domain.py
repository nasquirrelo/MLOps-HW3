
import os
import secrets
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from nimbus.api.auth import get_identity
from nimbus.storage.db import connect


app = FastAPI(title="NimbusDesk Domain API")


ServiceID = Literal["upload", "auth", "search"]


class TicketCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_id: ServiceID
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=2000)
    priority: Literal["P1", "P2", "P3"] = "P3"


@app.get("/health")
def health():
    with connect() as conn:
        conn.execute("SELECT 1")

    return {"status": "ok"}


@app.get("/account")
def get_account(identity=Depends(get_identity)):
    with connect() as conn:
        return conn.execute(
            """
            SELECT * FROM domain.accounts
            WHERE tenant_id = %s
            """,
            (identity["tenant_id"],),
        ).fetchone()


@app.get("/status/{service_id}")
def get_service_status(
    service_id: ServiceID,
    identity=Depends(get_identity),
):
    with connect() as conn:
        result = conn.execute(
            """
            SELECT s.*
            FROM domain.service_statuses AS s
            JOIN domain.accounts AS a
                ON s.region = a.region
            WHERE a.tenant_id = %s
                AND s.service_id = %s
            """,
            (identity["tenant_id"], service_id),
        ).fetchone()

    if result is None:
        raise HTTPException(404, "Service not found")

    return result


@app.get("/tickets/{ticket_id}")
def get_ticket(
    ticket_id: str,
    identity=Depends(get_identity),
):
    with connect() as conn:
        ticket = conn.execute(
            """
            SELECT ticket_id, user_id, tenant_id,
                   service_id, subject, description,
                   priority, status
            FROM domain.tickets
            WHERE ticket_id = %s
              AND user_id = %s
              AND tenant_id = %s
            """,
            (
                ticket_id,
                identity["user_id"],
                identity["tenant_id"],
            ),
        ).fetchone()

    if ticket is None:
        raise HTTPException(404, "Ticket not found")

    return ticket


@app.post("/tickets")
def create_ticket(
    body: TicketCreate,
    identity=Depends(get_identity),
    idempotency_key: str = Header(
        min_length=1, max_length=128
    ),
    x_internal_key: str = Header(default=""),
    x_lose_response: bool = Header(default=False),
):
    expected = os.environ.get("DOMAIN_INTERNAL_KEY")

    if not expected or not secrets.compare_digest(
        x_internal_key.encode(), expected.encode()
    ):
        raise HTTPException(403, "Forbidden")

    ticket_id = f"T-{uuid4().hex[:12]}"

    with connect() as conn:
        ticket = conn.execute(
            """
            INSERT INTO domain.tickets
                (ticket_id, user_id, tenant_id,
                 service_id, subject, description,
                 priority, status, idempotency_key)
            VALUES
                (%s, %s, %s, %s, %s, %s, %s, 'open', %s)
            ON CONFLICT (user_id, idempotency_key)
                DO NOTHING
            RETURNING *
            """,
            (
                ticket_id,
                identity["user_id"],
                identity["tenant_id"],
                body.service_id,
                body.subject,
                body.description,
                body.priority,
                idempotency_key,
            ),
        ).fetchone()

        created = ticket is not None

        if not created:
            ticket = conn.execute(
                """
                SELECT * FROM domain.tickets
                WHERE user_id = %s
                  AND idempotency_key = %s
                """,
                (identity["user_id"], idempotency_key),
            ).fetchone()

            for field, value in body.model_dump().items():
                if ticket[field] != value:
                    raise HTTPException(
                        409,
                        "Idempotency key conflict",
                    )

    if created and x_lose_response:
        raise HTTPException(
            503, "Simulated failure after commit"
        )

    return {
        "ticket_id": ticket["ticket_id"],
        "status": ticket["status"],
        "replay": not created,
    }
