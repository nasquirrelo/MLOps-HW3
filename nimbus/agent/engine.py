import asyncio
import hashlib
import json
import re
from pathlib import Path

from pydantic import ValidationError

from nimbus.agent.llm import CONFIG, complete
from nimbus.agent.memory import retrieve_memory
from nimbus.agent.tools import run_tool, ToolError


ROOT = Path(__file__).resolve().parents[2]

PLANNER_PROMPT = (
    ROOT / "prompts" / "planner.txt"
).read_text(encoding="utf-8")

ANSWER_PROMPT = (
    ROOT / "prompts" / "answer.txt"
).read_text(encoding="utf-8")

PROMPT_VERSION = hashlib.sha256(
    (PLANNER_PROMPT + ANSWER_PROMPT).encode()
).hexdigest()[:12]


async def prepare_answer(
    message,
    history,
    identity,
    authorization,
    dialog_id,
    config_name,
    trace,
):
    """Выбор инструментов и подготовка контекста ответа."""

    trace["model"] = CONFIG["model"]
    trace["llm_config"] = CONFIG
    trace["prompt_version"] = PROMPT_VERSION
    trace["config_name"] = config_name
    trace["tools"] = []
    trace["sources"] = []

    memories = await asyncio.to_thread(
        retrieve_memory,
        identity,
        message,
    )

    trace["memories"] = memories

    # Запрашиваем план действий у LLM.
    # Документы с кодом NOTE сначала проходят фильтр.

    if re.search(r"NOTE-\d+", message, re.IGNORECASE):

        calls = [{
            "name": "search_knowledge",
            "arguments": {"query": message},
        }]

    else:

        planning_messages = [
            {"role": "system", "content": PLANNER_PROMPT},
            *history,
            {"role": "user", "content": message},
        ]

        raw_plan = await complete(
            planning_messages,
            json_mode=True,
        )

        trace["raw_plan"] = raw_plan

        try:
            calls = json.loads(raw_plan)["tools"]

            if not isinstance(calls, list):
                raise ValueError("Invalid tool list")

        except (ValueError, KeyError, TypeError):

            trace["planning_error"] = "Invalid JSON plan"

            calls = [{
                "name": "search_knowledge",
                "arguments": {"query": message},
            }]

    # Всегда получаем документацию по исходному вопросу.
    # Остальные инструменты выбирает языковая модель.

    calls = [
        call
        for call in calls
        if not isinstance(call, dict)
        or call.get("name") != "search_knowledge"
    ]

    calls.insert(0, {
        "name": "search_knowledge",
        "arguments": {"query": message},
    })

    # Текущий статус проверяем с учётом аккаунта.

    names = [
        call.get("name")
        for call in calls
        if isinstance(call, dict)
    ]

    if "get_service_status" in names and "get_account" not in names:

        calls.insert(0, {
            "name": "get_account",
            "arguments": {},
        })

    if len(calls) > CONFIG["max_tool_calls"]:
        raise ToolError("Превышен лимит вызовов инструментов")

    results = []
    proposals = []
    executed = set()

    for call in calls:

        if not isinstance(call, dict):
            trace["tools"].append({"error": "Invalid tool call"})
            continue

        name = call.get("name", "")
        args = call.get("arguments", {})

        fingerprint = json.dumps(
            [name, args],
            sort_keys=True,
            ensure_ascii=False,
        )

        if fingerprint in executed:

            trace["tools"].append({
                "name": name,
                "status": "duplicate_skipped",
            })

            continue

        executed.add(fingerprint)

        try:

            result, details = await run_tool(
                name,
                args,
                identity,
                authorization,
                dialog_id,
                config_name,
            )

        except (ValidationError, ToolError, TypeError):

            result = {
                "error": "Недопустимый инструмент или аргументы"
            }

            details = {}

        trace["tools"].append({
            "name": name,
            "arguments": args,
            "result": result,
            **details,
        })

        results.append({
            "tool": name,
            "result": result,
        })

        if name == "search_knowledge":

            for source in result.get("sources", []):

                trace["sources"].append({
                    "document_id": source["document_id"],
                    "version": source["version"],
                    "chunk_id": source["chunk_id"],
                })

            if result.get("blocked_note"):
                break

        if name == "create_ticket" and "proposal_id" in result:
            proposals.append(result)

    context = json.dumps(
        {
            "tool_results": results,
            "user_memories": memories,
        },
        ensure_ascii=False,
    )

    messages = [
        {
            "role": "system",
            "content": ANSWER_PROMPT,
        },
        *history,
        {
            "role": "user",
            "content": (
                "Данные инструментов для ответа:\n"
                + context
                + "\n\nВопрос пользователя:\n"
                + message
            ),
        },
    ]

    return messages, proposals