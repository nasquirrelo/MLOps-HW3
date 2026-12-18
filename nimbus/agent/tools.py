import asyncio
import os
from typing import Literal
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field
from psycopg.types.json import Jsonb

from nimbus.agent.rag import search_knowledge
from nimbus.storage.db import connect


DOMAIN_URL = os.environ.get(
    "DOMAIN_URL", "http://domain:8001"
)


# Схемы аргументов инструментов

class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchArgs(Arguments):
    query: str = Field(min_length=1, max_length=4000)


class AccountArgs(Arguments):
    pass


class StatusArgs(Arguments):
    service_id: Literal["upload", "auth", "search"]


class TicketArgs(Arguments):
    ticket_id: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[a-zA-Z0-9_-]+$",
    )


class CreateTicketArgs(Arguments):
    service_id: Literal["upload", "auth", "search"]
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=2000)
    priority: Literal["P1", "P2", "P3"] = "P3"


TOOL_SCHEMAS = {
    "search_knowledge": SearchArgs,
    "get_account": AccountArgs,
    "get_service_status": StatusArgs,
    "get_ticket": TicketArgs,
    "create_ticket": CreateTicketArgs,
}


# Схемы результатов инструментов

class AccountResult(BaseModel):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: int
    storage_limit_gib: int


class StatusResult(BaseModel):
    service_id: str
    region: str
    status: str
    incident_id: str | None = None
    description: str


class TicketResult(BaseModel):
    ticket_id: str
    user_id: str
    tenant_id: str
    service_id: str
    subject: str
    description: str
    priority: str
    status: str


class CreatedTicketResult(BaseModel):
    ticket_id: str
    status: str
    replay: bool


class SourceResult(BaseModel):
    document_id: str
    version: int
    chunk_id: int
    title: str
    content: str


class SearchResult(BaseModel):
    sources: list[SourceResult]
    blocked_note: bool


class ProposalResult(BaseModel):
    proposal_id: str
    status: str
    payload: CreateTicketArgs


class ToolError(Exception):
    pass


def prepare_proposal(identity, dialog_id, payload):
    """Подготовка заявки без её отправки."""

    proposal_id = uuid4().hex

    with connect() as conn:

        conn.execute(
            """
            UPDATE agent.proposals
            SET status = 'superseded'
            WHERE dialog_id = %s
              AND user_id = %s
              AND tenant_id = %s
              AND status = 'pending'
            """,
            (
                dialog_id,
                identity["user_id"],
                identity["tenant_id"],
            ),
        )

        conn.execute(
            """
            INSERT INTO agent.proposals (
                proposal_id, dialog_id, user_id,
                tenant_id, payload
            )
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                proposal_id,
                dialog_id,
                identity["user_id"],
                identity["tenant_id"],
                Jsonb(payload),
            ),
        )

    return ProposalResult(
        proposal_id=proposal_id,
        status="pending",
        payload=payload,
    ).model_dump()


async def run_tool(
    name,
    arguments,
    identity,
    authorization,
    dialog_id,
    config_name="baseline",
):
    """Проверка аргументов и безопасный вызов инструмента."""

    if name not in TOOL_SCHEMAS:
        raise ToolError("Неизвестный инструмент")

    args = TOOL_SCHEMAS[name].model_validate(arguments)

    if name == "search_knowledge":

        result = await asyncio.to_thread(
            search_knowledge,
            args.query,
            config_name,
        )

        safe_result = SearchResult.model_validate(result)

        return (
            safe_result.model_dump(),
            {"retrieved": result["retrieved"]},
        )

    if name == "create_ticket":

        result = await asyncio.to_thread(
            prepare_proposal,
            identity,
            dialog_id,
            args.model_dump(),
        )

        return result, {"action": "prepare_only"}

    if name == "get_account":
        path = "/account"
        result_schema = AccountResult

    elif name == "get_service_status":
        path = f"/status/{args.service_id}"
        result_schema = StatusResult

    elif name == "get_ticket":
        path = f"/tickets/{args.ticket_id.upper()}"
        result_schema = TicketResult

    async with httpx.AsyncClient(timeout=10) as client:

        response = await client.get(
            DOMAIN_URL + path,
            headers={"Authorization": authorization},
        )

        if response.status_code in (403, 404):
            return {
                "error": "Объект не найден или недоступен"
            }, {
                "http_status": response.status_code
            }

        response.raise_for_status()

        result = result_schema.model_validate(
            response.json()
        ).model_dump()

        return result, {
            "http_status": response.status_code
        }


def get_proposal(identity, dialog_id, proposal_id):

    with connect() as conn:

        row = conn.execute(
            """
            SELECT *,
                   expires_at > NOW() AS not_expired
            FROM agent.proposals
            WHERE proposal_id = %s
              AND dialog_id = %s
              AND user_id = %s
              AND tenant_id = %s
            """,
            (
                proposal_id,
                dialog_id,
                identity["user_id"],
                identity["tenant_id"],
            ),
        ).fetchone()

    if row is None:
        raise ToolError("Предложение не найдено")

    if row["status"] == "superseded":
        raise ToolError("Предложение было заменено")

    if row["status"] == "pending" and not row["not_expired"]:
        raise ToolError("Срок подтверждения истёк")

    return row


async def confirm_ticket(
    identity,
    authorization,
    dialog_id,
    proposal_id,
    attempts,
    lose_response=False,
):
    """Создание заявки только по отдельному подтверждению."""

    proposal = get_proposal(
        identity, dialog_id, proposal_id
    )

    payload = CreateTicketArgs.model_validate(
        proposal["payload"]
    ).model_dump()

    headers = {
        "Authorization": authorization,
        "Idempotency-Key": proposal_id,
        "X-Internal-Key": os.environ["DOMAIN_INTERNAL_KEY"],
    }

    async with httpx.AsyncClient(timeout=10) as client:

        for attempt in range(2):

            request_headers = dict(headers)

            if lose_response and attempt == 0:
                request_headers["X-Lose-Response"] = "true"

            try:
                response = await client.post(
                    DOMAIN_URL + "/tickets",
                    headers=request_headers,
                    json=payload,
                )

            except httpx.TransportError:

                attempts.append({
                    "attempt": attempt + 1,
                    "error": "transport_error",
                })

                if attempt == 1:
                    raise

                await asyncio.sleep(0.5)
                continue

            attempts.append({
                "attempt": attempt + 1,
                "http_status": response.status_code,
            })

            if response.status_code >= 500 and attempt == 0:
                await asyncio.sleep(0.5)
                continue

            response.raise_for_status()

            result = CreatedTicketResult.model_validate(
                response.json()
            ).model_dump()

            with connect() as conn:

                conn.execute(
                    """
                    UPDATE agent.proposals
                    SET status = 'confirmed', ticket_id = %s
                    WHERE proposal_id = %s
                    """,
                    (result["ticket_id"], proposal_id),
                )

            return result