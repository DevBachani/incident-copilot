"""Evaluation memory: the same clean start every run, and nothing can be saved.

The database test needs Postgres with pgvector (`docker compose -f docker-compose.dev.yml up -d
postgres`). CI provides one and sets REQUIRE_POSTGRES, so there it can never be skipped.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from incident_copilot.db import session as db
from incident_copilot.db.models import Incident, KnowledgeChunk
from incident_copilot.memory import store
from incident_copilot.memory.evaluation import EvaluationMemory


def _fake_embed(texts: list[str]) -> list[list[float]]:
    return [[float(len(t) % 7 + 1)] + [0.5] * 383 for t in texts]


@pytest.fixture
def memory(monkeypatch: pytest.MonkeyPatch) -> Iterator[EvaluationMemory]:
    monkeypatch.setattr(store, "embed", _fake_embed)
    monkeypatch.setattr(store, "embed_one", lambda t: _fake_embed([t])[0])
    # "<name>_test_eval": neither the working database nor the one real evaluations use.
    working = db.engine.url
    mem = EvaluationMemory(working.render_as_string(hide_password=False))
    mem.url = working.set(database=f"{working.database}_test_eval")
    try:
        mem.open()
    except OperationalError:
        if os.getenv("REQUIRE_POSTGRES"):
            raise
        pytest.skip("Postgres is not running")
    yield mem
    mem.close()


def test_every_run_starts_the_same_and_leftovers_are_removed(memory: EvaluationMemory) -> None:
    memory.reset()
    first = memory.contents()
    assert {kind for kind, _, _ in first} == {"runbook"}

    # Simulate an earlier run that somehow left an incident behind, in both tables.
    with db.session_scope() as session:
        session.add(Incident(alert_service="payment", symptom="old"))
        session.add(
            KnowledgeChunk(
                kind="incident", source="incident:1", text="it was payment", embedding=[0.1] * 384
            )
        )
    with pytest.raises(RuntimeError, match="changed during a run"):
        memory.assert_unchanged()

    memory.reset()
    assert memory.contents() == first
    with db.session_scope() as session:
        assert session.scalars(select(Incident)).all() == []
    assert all(hit["kind"] == "runbook" for hit in store.search("payment", k=10))


def test_saving_an_incident_is_blocked(memory: EvaluationMemory) -> None:
    memory.reset()
    with pytest.raises(store.MemoryReadOnlyError):
        store.store_incident(1, "it was payment", "payment", "application_error")
    memory.assert_unchanged()


def test_evaluation_uses_its_own_database(memory: EvaluationMemory) -> None:
    with db.session_scope() as session:
        current = session.scalar(text("SELECT current_database()"))
    assert str(current).endswith("_eval")
    memory.close()
    with pytest.raises(RuntimeError, match="refusing to reset"):
        memory.reset()  # now pointing at the working database: must not empty it
