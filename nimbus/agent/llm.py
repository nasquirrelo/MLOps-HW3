import asyncio
import json
import os
from pathlib import Path

import httpx


ROOT = Path(__file__).resolve().parents[2]

CONFIG = json.loads(
    (ROOT / "conf" / "llm.json").read_text(encoding="utf-8")
)

OLLAMA_URL = os.environ.get(
    "OLLAMA_URL", "http://ollama:11434"
)


def make_payload(messages, stream, json_mode=False):
    payload = {
        "model": CONFIG["model"],
        "messages": messages,
        "stream": stream,
        "options": {
            "temperature": CONFIG["temperature"],
            "num_ctx": CONFIG["num_ctx"],
            "num_predict": (
                CONFIG["max_decision_tokens"]
                if json_mode
                else CONFIG["max_answer_tokens"]
            ),
        },
    }

    if json_mode:
        payload["format"] = "json"

    return payload


async def complete(messages, json_mode=False):
    """Получение полного ответа модели."""

    payload = make_payload(
        messages, stream=False, json_mode=json_mode
    )

    async with httpx.AsyncClient(
        timeout=CONFIG["timeout_seconds"]
    ) as client:

        for attempt in range(2):
            try:
                response = await client.post(
                    f"{OLLAMA_URL}/api/chat",
                    json=payload,
                )
                response.raise_for_status()
                result = response.json()

                if not result.get("done"):
                    raise RuntimeError("Incomplete LLM response")

                return result["message"]["content"]

            except httpx.HTTPStatusError as exc:
                if attempt == 1 or exc.response.status_code < 500:
                    raise

            except httpx.TransportError:
                if attempt == 1:
                    raise

            await asyncio.sleep(0.5)


async def stream_answer(messages):
    """Получение ответа модели по частям."""

    payload = make_payload(messages, stream=True)

    async with httpx.AsyncClient(
        timeout=CONFIG["timeout_seconds"]
    ) as client:

        async with client.stream(
            "POST",
            f"{OLLAMA_URL}/api/chat",
            json=payload,
        ) as response:

            response.raise_for_status()
            done = False

            async for line in response.aiter_lines():
                if not line:
                    continue

                chunk = json.loads(line)

                if chunk.get("error"):
                    raise RuntimeError(chunk["error"])

                text = chunk.get("message", {}).get("content", "")

                if text:
                    yield text

                if chunk.get("done"):
                    if chunk.get("done_reason") == "length":
                        raise RuntimeError("LLM output limit reached")

                    done = True
                    break

            if not done:
                raise RuntimeError("LLM stream interrupted")


async def demo():
    messages = [
        {
            "role": "user",
            "content": "Поздоровайся по-русски одним предложением.",
        }
    ]

    async for text in stream_answer(messages):
        print(text, end="", flush=True)

    print()


if __name__ == "__main__":
    asyncio.run(demo())