"""ORM models for the incident lifecycle.

incidents -> agent_runs -> evidence, plus approvals -> actions, and feedback.
Kept lean; Alembic migrations are added in the packaging phase (dev uses create_all).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class Base(DeclarativeBase):
    pass


class Incident(Base):
    __tablename__ = "incidents"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    alert_service: Mapped[str] = mapped_column(String(64))
    symptom: Mapped[str] = mapped_column(String(256))
    scenario_id: Mapped[str | None] = mapped_column(String(64), default=None)
    dedup_key: Mapped[str | None] = mapped_column(String(128), index=True, default=None)
    # open -> diagnosing -> awaiting_approval -> executing -> resolved | failed
    status: Mapped[str] = mapped_column(String(32), default="open")

    runs: Mapped[list[AgentRun]] = relationship(back_populates="incident")
    approvals: Mapped[list[Approval]] = relationship(back_populates="incident")


class AgentRun(Base):
    __tablename__ = "agent_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"))
    started_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    prompt_version: Mapped[str | None] = mapped_column(String(32), default=None)
    tool_calls: Mapped[int] = mapped_column(Integer, default=0)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    seconds: Mapped[float] = mapped_column(Float, default=0.0)
    report: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)

    incident: Mapped[Incident] = relationship(back_populates="runs")
    evidence: Mapped[list[Evidence]] = relationship(back_populates="run")


class Evidence(Base):
    __tablename__ = "evidence"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"))
    tool: Mapped[str] = mapped_column(String(64))
    finding: Mapped[str] = mapped_column(Text)

    run: Mapped[AgentRun] = relationship(back_populates="evidence")


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[int] = mapped_column(primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"))
    action: Mapped[str] = mapped_column(String(64))
    action_params: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    risk: Mapped[str] = mapped_column(String(16), default="medium")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    approver: Mapped[str | None] = mapped_column(String(128), default=None)
    decision: Mapped[str] = mapped_column(
        String(16), default="pending"
    )  # pending|approved|rejected

    incident: Mapped[Incident] = relationship(back_populates="approvals")


class Action(Base):
    __tablename__ = "actions"

    id: Mapped[int] = mapped_column(primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"))
    approval_id: Mapped[int] = mapped_column(ForeignKey("approvals.id"))
    kind: Mapped[str] = mapped_column(String(64))
    params: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|done|failed
    result: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Feedback(Base):
    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"))
    rating: Mapped[int | None] = mapped_column(Integer, default=None)
    note: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class KnowledgeChunk(Base):
    """A runbook section or a past-incident summary, with its embedding (RAG memory)."""

    __tablename__ = "knowledge"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # "runbook" | "incident"
    source: Mapped[str] = mapped_column(String(128))
    service: Mapped[str | None] = mapped_column(String(64), default=None)
    category: Mapped[str | None] = mapped_column(String(64), default=None)
    text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float]] = mapped_column(Vector(384))
