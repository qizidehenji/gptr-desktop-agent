"""Async database layer for reports, research tasks and task events.

Default backend is SQLite via ``aiosqlite`` (``DATABASE_URL`` unset ->
``sqlite+aiosqlite:///./data/gptr.db``). Point ``DATABASE_URL`` at a
MySQL/PostgreSQL async URL (e.g. ``mysql+asyncmy://user:pw@host/db``) to
move the same schema onto a server database without touching call sites.
"""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    select,
)
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

DEFAULT_DATABASE_URL = "sqlite+aiosqlite:///./data/gptr.db"

# Task lifecycle -----------------------------------------------------------------
TASK_STATUS_QUEUED = "queued"
TASK_STATUS_RUNNING = "running"
TASK_STATUS_SUCCEEDED = "succeeded"
TASK_STATUS_FAILED = "failed"
TASK_STATUS_CANCELLED = "cancelled"
TERMINAL_TASK_STATUSES = frozenset(
    {TASK_STATUS_SUCCEEDED, TASK_STATUS_FAILED, TASK_STATUS_CANCELLED}
)


def now_ms() -> int:
    """Current wall-clock time in milliseconds."""
    return int(time.time() * 1000)


def database_url() -> str:
    return os.getenv("DATABASE_URL") or DEFAULT_DATABASE_URL


class Base(DeclarativeBase):
    pass


class ReportRecord(Base):
    """Stored research report (replaces the old data/reports.json file)."""

    __tablename__ = "reports"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    question: Mapped[Optional[str]] = mapped_column(Text)
    answer: Mapped[Optional[str]] = mapped_column(Text)
    brief: Mapped[Optional[dict]] = mapped_column(JSON)
    ordered_data: Mapped[list] = mapped_column(JSON, default=list)
    chat_messages: Mapped[list] = mapped_column(JSON, default=list)
    timestamp: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    created_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    updated_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)

    def to_api_dict(self) -> dict[str, Any]:
        """Return the dict shape the existing /api/reports endpoints expose."""
        result: dict[str, Any] = {
            "id": self.id,
            "question": self.question,
            "answer": self.answer,
            "orderedData": self.ordered_data or [],
            "chatMessages": self.chat_messages or [],
            "timestamp": self.timestamp,
        }
        if self.brief is not None:
            result["brief"] = self.brief
        return result


class ResearchTaskRecord(Base):
    """Durable research task state (queue -> running -> terminal)."""

    __tablename__ = "research_tasks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    report_id: Mapped[Optional[str]] = mapped_column(String(255))
    query: Mapped[str] = mapped_column(Text)
    report_type: Mapped[str] = mapped_column(String(64), default="research_report")
    report_source: Mapped[str] = mapped_column(String(32), default="web")
    tone: Mapped[str] = mapped_column(String(64), default="Objective")
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default=TASK_STATUS_QUEUED, index=True)
    stage: Mapped[Optional[str]] = mapped_column(String(64))
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[Optional[str]] = mapped_column(Text)
    result_report_id: Mapped[Optional[str]] = mapped_column(String(255))
    sources: Mapped[list] = mapped_column(JSON, default=list)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=1)
    timeout_s: Mapped[Optional[int]] = mapped_column(Integer)
    budget_usd: Mapped[Optional[float]] = mapped_column(Float)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    step_costs: Mapped[dict] = mapped_column(JSON, default=dict)
    fact_check: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    updated_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    started_at: Mapped[Optional[int]] = mapped_column(BigInteger)
    finished_at: Mapped[Optional[int]] = mapped_column(BigInteger)

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "report_id": self.report_id,
            "query": self.query,
            "report_type": self.report_type,
            "report_source": self.report_source,
            "tone": self.tone,
            "config": self.config or {},
            "status": self.status,
            "stage": self.stage,
            "progress": self.progress,
            "error": self.error,
            "result_report_id": self.result_report_id,
            "sources": self.sources or [],
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "timeout_s": self.timeout_s,
            "budget_usd": self.budget_usd,
            "cost_usd": self.cost_usd,
            "step_costs": self.step_costs or {},
            "fact_check": self.fact_check,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class TaskEventRecord(Base):
    """Append-only event log for a task; drives progress replay/reconnect."""

    __tablename__ = "task_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("research_tasks.id", ondelete="CASCADE")
    )
    seq: Mapped[int] = mapped_column(Integer)
    type: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)

    __table_args__ = (
        UniqueConstraint("task_id", "seq", name="uq_task_events_task_seq"),
        Index("ix_task_events_task_seq", "task_id", "seq"),
    )

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "task_id": self.task_id,
            "type": self.type,
            "payload": self.payload or {},
            "created_at": self.created_at,
        }


class Database:
    """Owns the async engine/session factory for one database URL."""

    def __init__(self, url: str | None = None):
        self._url = url
        self._engine: Optional[AsyncEngine] = None
        self._sessionmaker: Optional[async_sessionmaker[AsyncSession]] = None

    @property
    def url(self) -> str:
        # Resolved lazily so DATABASE_URL set after import (tests, run scripts) applies.
        return self._url or database_url()

    def _ensure_sqlite_dir(self) -> None:
        if not self.url.startswith("sqlite"):
            return
        path = make_url(self.url).database
        if not path or path == ":memory:":
            return
        Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

    def _build_engine(self) -> AsyncEngine:
        self._ensure_sqlite_dir()
        engine = create_async_engine(self.url, future=True)
        if self.url.startswith("sqlite"):
            @event.listens_for(engine.sync_engine, "connect")
            def _sqlite_pragmas(dbapi_conn, _record):
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()
        return engine

    @property
    def engine(self) -> AsyncEngine:
        if self._engine is None:
            self._engine = self._build_engine()
        return self._engine

    @property
    def sessionmaker(self) -> async_sessionmaker[AsyncSession]:
        if self._sessionmaker is None:
            self._sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)
        return self._sessionmaker

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.sessionmaker() as session:
            yield session

    async def create_all(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await self._add_missing_columns()

    async def _add_missing_columns(self) -> None:
        """Additive migration for SQLite: create_all never alters existing tables,
        so columns added to a model later (e.g. research_tasks.fact_check) are
        appended with ALTER TABLE ... ADD COLUMN."""
        if not self.url.startswith("sqlite"):
            return
        from sqlalchemy import inspect, text

        table_names = list(Base.metadata.tables.keys())

        async with self.engine.begin() as conn:
            def _ddl(sync_conn):
                inspector = inspect(sync_conn)
                statements = []
                for table_name in table_names:
                    if not inspector.has_table(table_name):
                        continue
                    existing = {col["name"] for col in inspector.get_columns(table_name)}
                    for col in Base.metadata.tables[table_name].columns:
                        if col.name in existing:
                            continue
                        col_type = col.type.compile(dialect=self.engine.dialect)
                        statements.append(
                            f'ALTER TABLE "{table_name}" ADD COLUMN "{col.name}" {col_type}'
                        )
                return statements

            for statement in await conn.run_sync(_ddl):
                await conn.execute(text(statement))

    async def dispose(self) -> None:
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None
            self._sessionmaker = None


# Process-wide default database; tests build their own Database(url).
default_db = Database()
