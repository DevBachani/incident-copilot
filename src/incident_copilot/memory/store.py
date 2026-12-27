"""Ingest runbooks and retrieve the most relevant memory for an alert.

Retrieval is a nearest-neighbour search in vector space: embed the query, then ask
Postgres for the rows whose embeddings are closest (pgvector cosine distance).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import delete, select

from ..db.models import KnowledgeChunk
from ..db.session import init_db, session_scope
from .embeddings import embed, embed_one

RUNBOOKS_DIR = Path("runbooks")

_read_only = False


class MemoryReadOnlyError(RuntimeError):
    pass


def set_read_only(value: bool) -> None:
    """Evaluation turns this on, so that no run can save an incident for a later run."""
    global _read_only
    _read_only = value


def ingest_runbooks(directory: Path = RUNBOOKS_DIR) -> int:
    """(Re)embed every runbook file into the knowledge table. Idempotent."""
    init_db()
    files = sorted(directory.glob("*.md"))
    texts = [f.read_text(encoding="utf-8") for f in files]
    vectors = embed(texts)
    with session_scope() as session:
        session.execute(delete(KnowledgeChunk).where(KnowledgeChunk.kind == "runbook"))
        for file, body, vector in zip(files, texts, vectors, strict=True):
            session.add(
                KnowledgeChunk(
                    kind="runbook",
                    source=file.name,
                    text=body,
                    embedding=vector,
                )
            )
    return len(files)


def store_incident(incident_id: int, summary: str, service: str, category: str) -> None:
    """Remember a resolved incident so future ones can retrieve it."""
    if _read_only:
        raise MemoryReadOnlyError("saving incidents is off during evaluation")
    vector = embed_one(f"{service} {category}: {summary}")
    with session_scope() as session:
        session.add(
            KnowledgeChunk(
                kind="incident",
                source=f"incident:{incident_id}",
                service=service,
                category=category,
                text=summary,
                embedding=vector,
            )
        )


def search(query: str, k: int = 3) -> list[dict[str, Any]]:
    """Return the k most relevant runbooks/past incidents for a query."""
    qvec = embed_one(query)
    with session_scope() as session:
        rows = session.scalars(
            select(KnowledgeChunk).order_by(KnowledgeChunk.embedding.cosine_distance(qvec)).limit(k)
        ).all()
        return [
            {"source": r.source, "kind": r.kind, "category": r.category, "text": r.text[:600]}
            for r in rows
        ]
