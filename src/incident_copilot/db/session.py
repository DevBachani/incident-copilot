"""Engine + session factory. `init_db()` creates tables for dev (Alembic later)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import URL, create_engine, make_url, text
from sqlalchemy.orm import Session, sessionmaker

from ..config import get_settings
from .models import Base


def with_driver(url: str | URL) -> URL:
    return make_url(url).set(drivername="postgresql+psycopg")  # psycopg (v3) driver


engine = create_engine(with_driver(get_settings().database_url), pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def use_database(url: str | URL) -> None:
    """Point this process at another database (evaluation uses its own)."""
    global engine
    engine.dispose()
    engine = create_engine(with_driver(url), pool_pre_ping=True)
    SessionLocal.configure(bind=engine)


def init_db() -> None:
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))  # pgvector
    Base.metadata.create_all(engine)


@contextmanager
def session_scope() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
