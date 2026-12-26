"""Clean, read-only memory for evaluation runs.

Evaluation never touches the working database. It uses its own database, which is emptied
and refilled with only the repair guides before EVERY run, and saving incidents is blocked.
"""

from __future__ import annotations

import hashlib
from typing import Any

from sqlalchemy import create_engine, make_url, select, text

from ..config import get_settings
from ..db import session as db
from ..db.models import Base, KnowledgeChunk
from . import store

_SUFFIX = "_eval"

Fingerprint = list[tuple[str, str, str]]  # (kind, source, hash of text)


class EvaluationMemory:
    def __init__(self, database_url: str | None = None) -> None:
        working = make_url(database_url or get_settings().database_url)
        self.url = working.set(database=f"{working.database}{_SUFFIX}")
        self._working = working
        self._expected: Fingerprint = []

    def open(self) -> None:
        """Create the evaluation database if needed, switch to it, and block saving."""
        admin = create_engine(db.with_driver(self._working), isolation_level="AUTOCOMMIT")
        with admin.connect() as conn:
            query = text("SELECT 1 FROM pg_database WHERE datname = :name")
            if conn.scalar(query, {"name": self.url.database}) is None:
                conn.execute(text(f'CREATE DATABASE "{self.url.database}"'))
        admin.dispose()
        db.use_database(self.url)
        store.set_read_only(True)

    def reset(self) -> None:
        """Empty the evaluation database, then load only the repair guides."""
        if not str(db.engine.url.database).endswith(_SUFFIX):
            raise RuntimeError("refusing to reset a database that is not the evaluation database")
        Base.metadata.drop_all(db.engine)
        store.ingest_runbooks()
        now = self.contents()
        if not now or any(kind != "runbook" for kind, _, _ in now):
            raise RuntimeError(f"evaluation memory is not clean: {now}")
        if self._expected and now != self._expected:
            raise RuntimeError("repair guides changed between runs; start the evaluation again")
        self._expected = now
        # The agent ignores memory errors, so a broken search must be caught here instead.
        if not store.search("service is slow", k=1):
            raise RuntimeError("evaluation memory search returned nothing")

    def assert_unchanged(self) -> None:
        if self.contents() != self._expected:
            raise RuntimeError("evaluation memory was changed during a run")

    def contents(self) -> Fingerprint:
        with db.session_scope() as session:
            rows: list[Any] = list(session.scalars(select(KnowledgeChunk)))
            return sorted(
                (r.kind, r.source, hashlib.sha256(r.text.encode()).hexdigest()) for r in rows
            )

    def close(self) -> None:
        store.set_read_only(False)
        db.use_database(self._working)
