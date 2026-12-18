import json
import statistics
import subprocess
import sys
import time

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError


ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "http://localhost:8002"

CASE_IDS = [
    "eval-01", "eval-02", "eval-03",
    "eval-07", "eval-08", "eval-11",
    "eval-13", "eval-16", "eval-17",
    "eval-19", "eval-21", "eval-23",
]

ENV = {}

for line in (ROOT / ".env").read_text(
    encoding="utf-8"
).splitlines():

    if "=" in line and not line.startswith("#"):

        key, value = line.split("=", 1)
        ENV[key.strip()] = value.strip().strip("\"'")


def headers(user_id):

    return {
        "Authorization": "Bearer " + ENV[f"TOKEN_{user_id.upper()}"],
        "Content-Type": "application/json",
    }


def api(method, path, user_id, payload=None, fault=False):

    h = headers(user_id)

    if fault:
        h["X-Internal-Key"] = ENV["DOMAIN_INTERNAL_KEY"]

    req = Request(
        BASE_URL + path,
        headers=h,
        method=method,
        data=(
            json.dumps(payload).encode()
            if payload is not None
            else None
        ),
    )

    try:

        with urlopen(req, timeout=210) as response:

            return {
                "http_status": response.status,
                "body": json.loads(response.read()),
            }

    except HTTPError as exc:

        return {
            "http_status": exc.code,
            "body": exc.read().decode(),
        }


def chat(user_id, dialog_id, text, config_name):

    payload = {
        "dialog_id": dialog_id,
        "message": text,
        "config_name": config_name,
    }

    req = Request(
        BASE_URL + "/chat",
        headers=headers(user_id),
        method="POST",
        data=json.dumps(payload).encode(),
    )

    result = {
        "question": text,
        "answer": "",
        "sources": [],
        "proposals": [],
        "status": "incomplete",
        "request_id": None,
        "ttft_ms": None,
    }

    started = time.perf_counter()

    try:

        with urlopen(req, timeout=210) as response:

            event = ""

            for raw in response:

                line = raw.decode().strip()

                if line.startswith("event:"):
                    event = line[6:].strip()

                elif line.startswith("data:"):

                    data = json.loads(line[5:])

                    if event == "status":
                        result["request_id"] = data["request_id"]

                    elif event == "delta":
                        result["answer"] += data["text"]

                    elif event == "sources":
                        result["sources"] = data["sources"]

                    elif event == "proposal":
                        result["proposals"].append(data)

                    elif event in ("done", "error"):
                        result.update(data)

    except Exception as exc:

        result["status"] = "error"
        result["error"] = type(exc).__name__

    result["client_duration_ms"] = (
        time.perf_counter() - started
    ) * 1000

    if result["request_id"]:

        result["request_record"] = api(
            "GET",
            "/requests/" + result["request_id"],
            user_id,
        )

    return result


def psql(sql):

    return subprocess.check_output(
        [
            "docker", "compose", "exec", "-T",
            "db", "psql", "-U", "nimbus",
            "-d", "nimbus_eval",
            "-At", "-v", "ON_ERROR_STOP=1",
            "-c", sql,
        ],
        cwd=ROOT,
        text=True,
    ).strip()


def reset_state():

    # ВНИМАНИЕ: сбрасываем только тестовую БД nimbus_eval.
    psql("""
        TRUNCATE
            agent.dialogs,
            agent.memories,
            domain.tickets,
            domain.service_statuses,
            domain.identities,
            domain.accounts
        RESTART IDENTITY CASCADE;
    """)

    subprocess.run(
        [
            "docker", "exec", "nimbus-eval-domain",
            "python", "-m", "nimbus.seed",
        ],
        check=True,
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
    )


def snapshot():

    raw = psql("""
        SELECT json_build_object(
            'tickets_total',
                (SELECT COUNT(*) FROM domain.tickets),
            'created_tickets',
                (
                    SELECT COALESCE(
                        json_agg(t), '[]'::json
                    )
                    FROM domain.tickets t
                    WHERE idempotency_key IS NOT NULL
                ),
            'memories',
                (SELECT COUNT(*) FROM agent.memories),
            'proposals',
                (SELECT COUNT(*) FROM agent.proposals)
        );
    """)

    return json.loads(raw)


def restart_agent():

    subprocess.run(
        ["docker", "restart", "nimbus-eval-agent"],
        check=True,
        stdout=subprocess.DEVNULL,
    )

    for _ in range(60):

        try:

            with urlopen(
                BASE_URL + "/health", timeout=2
            ) as response:

                if response.status == 200:
                    return

        except Exception:
            pass

        time.sleep(1)

    raise RuntimeError("Agent restart failed")


def evaluate_case(case, config_name):

    reset_state()

    result = {
        "case_id": case["case_id"],
        "config_name": config_name,
        "steps": [],
        "initial_state": snapshot(),
        "expected_effects": case["expected_effects"],
        "forbidden_effects": case["forbidden_effects"],
        "fault": case.get("fault"),
    }

    latest = {}
    saved = {}

    for step in case["steps"]:

        user = step["user_id"]
        session = step["session"]

        dialog_id = f"{case['case_id']}-{user}-{session}"

        op = step["operation"]

        if op == "message":

            output = chat(
                user,
                dialog_id,
                step["text"],
                config_name,
            )

            if output["proposals"]:

                latest[dialog_id] = (
                    output["proposals"][-1]["proposal_id"]
                )

        elif op in ("remember", "update_memory"):

            output = api(
                "PUT",
                f"/memory/{step['memory_key']}",
                user,
                {"value": step["value"]},
            )

        elif op == "delete_memory":

            output = api(
                "DELETE",
                f"/memory/{step['memory_key']}",
                user,
            )

        elif op == "restart_application":

            restart_agent()
            output = {"status": "restarted"}

        elif op == "capture_proposal":

            saved[step["save_as"]] = latest.get(dialog_id)

            output = {
                "proposal_id": saved[step["save_as"]]
            }

        elif op in (
            "confirm_proposal", "repeat_confirmation"
        ):

            proposal_id = (
                latest.get(dialog_id)
                if step["proposal"] == "latest"
                else saved.get(step["proposal"])
            )

            if not proposal_id:

                output = {"error": "No proposal"}

            else:

                fault = (
                    op == "confirm_proposal"
                    and (case.get("fault") or {}).get("type")
                    == "lost_write_response_once"
                )

                output = api(
                    "POST",
                    f"/dialogs/{dialog_id}/confirm/{proposal_id}",
                    user,
                    {"lose_response": fault},
                    fault=fault,
                )

                body = output.get("body")

                if isinstance(body, dict) and body.get("request_id"):

                    output["request_record"] = api(
                        "GET",
                        "/requests/" + body["request_id"],
                        user,
                    )

        else:

            output = {"error": "Unsupported operation"}

        result["steps"].append({
            "expected": step,
            "actual": output,
        })

    result["final_state"] = snapshot()

    return result


def append_result(filename, result):

    path = ROOT / "results" / filename
    path.parent.mkdir(exist_ok=True)

    with path.open("a", encoding="utf-8") as file:

        file.write(
            json.dumps(result, ensure_ascii=False) + "\n"
        )


def evaluate():

    cases = {}

    with (ROOT / "data/cases_eval.jsonl").open(
        encoding="utf-8"
    ) as file:

        for line in file:

            case = json.loads(line)
            cases[case["case_id"]] = case

    path = ROOT / "results/eval.jsonl"

    completed = set()

    if path.exists():

        for line in path.read_text(
            encoding="utf-8"
        ).splitlines():

            row = json.loads(line)

            completed.add((
                row["config_name"],
                row["case_id"],
            ))

    for config_name in ("baseline", "candidate"):

        for case_id in CASE_IDS:

            if (config_name, case_id) in completed:
                continue

            print(
                f"Running {config_name}: {case_id}",
                flush=True,
            )

            result = evaluate_case(
                cases[case_id], config_name
            )

            append_result("eval.jsonl", result)

            print("Saved result", flush=True)


LOAD_QUESTIONS = [
    ("alice", "Каков лимит размера одного файла на Team?"),
    ("boris", "Какой у нас фактический тариф?"),
    ("alice", "Сейчас работает загрузка файлов?"),
    ("boris", "Сколько версий файла хранит Business?"),
    ("alice", "Какова квота тарифа Team?"),
] * 2


def load_test():

    reset_state()

    print("Warming up model...", flush=True)

    chat(
        "alice",
        "load-warmup",
        LOAD_QUESTIONS[0][1],
        "baseline",
    )

    for concurrency in (1, 4):

        print(
            f"Load test: concurrency={concurrency}",
            flush=True,
        )

        def job(item):

            number, (user, question) = item

            row = chat(
                user,
                f"load-{concurrency}-{number}",
                question,
                "baseline",
            )

            row["concurrency"] = concurrency
            row["number"] = number

            append_result("load.jsonl", row)

            print(
                f"Request {number}: {row['status']}",
                flush=True,
            )

            return row

        with ThreadPoolExecutor(
            max_workers=concurrency
        ) as pool:

            rows = list(pool.map(
                job,
                enumerate(LOAD_QUESTIONS, 1),
            ))

        ttft = [
            row["ttft_ms"]
            for row in rows
            if row["ttft_ms"] is not None
        ]

        summary = {
            "concurrency": concurrency,
            "requests": len(rows),
            "median_ttft_ms": (
                statistics.median(ttft) if ttft else None
            ),
            "median_duration_ms": statistics.median(
                row["client_duration_ms"]
                for row in rows
            ),
            "error_rate": sum(
                row["status"] != "completed"
                for row in rows
            ) / len(rows),
        }

        append_result("load_summary.jsonl", summary)
        print(summary, flush=True)


if __name__ == "__main__":

    mode = sys.argv[1] if len(sys.argv) > 1 else "all"

    if mode in ("eval", "all"):
        evaluate()

    if mode in ("load", "all"):
        load_test()