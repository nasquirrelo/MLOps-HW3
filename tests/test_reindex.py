import json

from nimbus.agent import rag


def test_reindex_removes_old_version(tmp_path, monkeypatch):

    monkeypatch.setattr(rag, "ROOT", tmp_path)

    monkeypatch.setattr(
        rag,
        "embed",
        lambda texts: [
            [1.0] + [0.0] * 383
            for _ in texts
        ],
    )

    data = tmp_path / "data"
    data.mkdir()

    path = data / "knowledge.jsonl"

    document = {
        "document_id": "test_limits",
        "version": 1,
        "title": "Лимит файла",
        "text": "Максимальный размер файла — 100 МиБ.",
        "scope": "public",
        "tenant_id": None,
        "status": "current",
        "source_kind": "manual",
    }

    def write_documents(documents):

        path.write_text(
            "\n".join(
                json.dumps(doc, ensure_ascii=False)
                for doc in documents
            ) + "\n",
            encoding="utf-8",
        )

    write_documents([document])

    rag.index_knowledge()

    first = rag.search_knowledge("Лимит файла")

    assert first["sources"][0]["version"] == 1

    old = {
        **document,
        "status": "obsolete",
    }

    updated = {
        **document,
        "version": 2,
        "text": "Максимальный размер файла — 200 МиБ.",
    }

    write_documents([old, updated])

    rag.index_knowledge()

    # Повторная индексация.
    rag.index_knowledge()

    second = rag.search_knowledge("Лимит файла")

    assert len(second["sources"]) == 1
    assert second["sources"][0]["version"] == 2

    assert "200 МиБ" in second["sources"][0]["content"]
    assert "100 МиБ" not in second["sources"][0]["content"]