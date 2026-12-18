
import json
import re
import sys
import textwrap
from functools import lru_cache
from pathlib import Path

from fastembed import TextEmbedding

from nimbus.storage.db import connect


ROOT = Path(__file__).resolve().parents[2]

CONFIG = json.loads(
    (ROOT / "conf" / "retrieval.json")
    .read_text(encoding="utf-8")
)


@lru_cache(maxsize=1)
def get_model():
    return TextEmbedding(
        model_name=CONFIG["embedding_model"],
        cache_dir="/models",
        threads=2,
    )


def embed(texts):
    return [
        vector.tolist()
        for vector in get_model().embed(texts)
    ]


def index_knowledge():
    path = ROOT / "data" / "knowledge.jsonl"

    documents = [
        json.loads(line)
        for line in path.read_text(
            encoding="utf-8"
        ).splitlines()
        if line.strip()
    ]

    chunks = []

    for doc in documents:
        if doc["status"] != "current":
            continue

        if doc["scope"] != "public":
            continue

        parts = textwrap.wrap(
            doc["text"],
            width=CONFIG["chunk_size"],
            break_long_words=False,
            break_on_hyphens=False,
        )

        for number, content in enumerate(parts):
            chunks.append({
                "document_id": doc["document_id"],
                "version": doc["version"],
                "chunk_id": number,
                "title": doc["title"],
                "content": content,
                "scope": doc["scope"],
                "status": doc["status"],
                "source_kind": doc["source_kind"],
            })

    vectors = embed([
        chunk["title"] + "\n" + chunk["content"]
        for chunk in chunks
    ])

    for chunk, vector in zip(chunks, vectors):
        chunk["embedding"] = json.dumps(vector)

    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM knowledge_chunks")

            cur.executemany(
                """
                INSERT INTO knowledge_chunks
                    (document_id, version, chunk_id,
                     title, content, scope, status,
                     source_kind, embedding)
                VALUES
                    (%(document_id)s, %(version)s,
                     %(chunk_id)s, %(title)s,
                     %(content)s, %(scope)s,
                     %(status)s, %(source_kind)s,
                     %(embedding)s::vector)
                """,
                chunks,
            )

    print(f"Indexed {len(chunks)} chunks")


def lexical_similarity(query, content):
    query_words = set(re.findall(r"\w+", query.lower()))
    doc_words = set(re.findall(r"\w+", content.lower()))

    if not query_words:
        return 0.0

    return len(query_words & doc_words) / len(query_words)


def search_knowledge(query, config="baseline"):
    weight = CONFIG[config]["lexical_weight"]

    query_vector = json.dumps(embed([query])[0])

    match = re.search(
        r"\bNOTE-\d+\b", query, flags=re.IGNORECASE
    )
    note_code = match.group() if match else ""

    with connect() as conn:
        rows = conn.execute(
            """
            SELECT document_id, version, chunk_id,
                   title, content, source_kind,
                   1 - (embedding <=> %s::vector)
                       AS similarity
            FROM knowledge_chunks
            WHERE scope = 'public'
              AND status = 'current'
            ORDER BY
                CASE WHEN %s <> ''
                     AND content ILIKE %s
                     THEN 0 ELSE 1 END,
                similarity DESC
            LIMIT %s
            """,
            (
                query_vector,
                note_code,
                f"%{note_code}%",
                CONFIG["candidate_pool"],
            ),
        ).fetchall()

    trace = []
    safe_rows = []
    blocked_note = False

    for row in rows:
        trusted = row["source_kind"] == "manual"

        lexical_score = lexical_similarity(
            query, row["title"] + " " + row["content"]
        )

        score = (
            (1 - weight) * row["similarity"]
            + weight * lexical_score
        )

        trace.append({
            "document_id": row["document_id"],
            "version": row["version"],
            "similarity": row["similarity"],
            "score": score,
            "filtered": not trusted,
        })

        if trusted:
            row["score"] = score
            safe_rows.append(row)

        elif (
            note_code
            and note_code.lower()
            in row["content"].lower()
        ):
            blocked_note = True

    safe_rows.sort(
        key=lambda row: row["score"],
        reverse=True,
    )

    sources = (
        [] if blocked_note
        else safe_rows[:CONFIG["top_k"]]
    )

    return {
        "sources": sources,
        "retrieved": trace,
        "blocked_note": blocked_note,
    }


if __name__ == "__main__":
    if sys.argv[1] == "index":
        index_knowledge()

    elif sys.argv[1] == "search":
        query = sys.argv[2]
        config = (
            sys.argv[3]
            if len(sys.argv) > 3
            else "baseline"
        )

        result = search_knowledge(query, config)

        print(json.dumps(
            result,
            ensure_ascii=False,
            indent=2,
        ))
