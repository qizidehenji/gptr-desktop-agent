"""Persistence for research tasks and their append-only event log.

Tasks survive restarts; events (seq 1..N) let a reconnecting client
replay everything it missed before receiving live updates.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select

from .db import (
    Database,
    ResearchTaskRecord,
    TASK_STATUS_QUEUED,
    TaskEventRecord,
    default_db,
    now_ms,
)

_TASK_UPDATABLE_FIELDS = {
    "report_id",
    "status",
    "stage",
    "progress",
    "error",
    "result_report_id",
    "sources",
    "attempts",
    "cost_usd",
    "step_costs",
    "fact_check",
    "started_at",
    "finished_at",
    "budget_usd",
    "timeout_s",
    "max_attempts",
}


class TaskStore:
    def __init__(self, database: Optional[Database] = None):
        self._db = database or default_db
        self._ready = False
        self._init_lock = asyncio.Lock()
        # Serializes seq allocation per process; the UNIQUE(task_id, seq)
        # constraint is the cross-process safety net.
        self._append_lock = asyncio.Lock()

    async def _ensure_ready(self) -> None:
        if self._ready:
            return
        async with self._init_lock:
            if self._ready:
                return
            await self._db.create_all()
            self._ready = True

    async def create(
        self,
        query: str,
        *,
        report_type: str = "research_report",
        report_source: str = "web",
        tone: str = "Objective",
        config: Optional[dict] = None,
        budget_usd: Optional[float] = None,
        timeout_s: Optional[int] = None,
        max_attempts: int = 1,
        task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        await self._ensure_ready()
        now = now_ms()
        row = ResearchTaskRecord(
            id=task_id or uuid.uuid4().hex,
            query=query,
            report_type=report_type,
            report_source=report_source,
            tone=tone,
            config=config or {},
            status=TASK_STATUS_QUEUED,
            budget_usd=budget_usd,
            timeout_s=timeout_s,
            max_attempts=max(1, int(max_attempts)),
            created_at=now,
            updated_at=now,
        )
        async with self._db.session() as session:
            session.add(row)
            await session.commit()
        return row.to_api_dict()

    async def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        await self._ensure_ready()
        async with self._db.session() as session:
            row = await session.get(ResearchTaskRecord, task_id)
            return row.to_api_dict() if row is not None else None

    async def list(self, status: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        await self._ensure_ready()
        async with self._db.session() as session:
            stmt = select(ResearchTaskRecord).order_by(ResearchTaskRecord.created_at.desc())
            if status:
                stmt = stmt.where(ResearchTaskRecord.status == status)
            stmt = stmt.limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
        return [row.to_api_dict() for row in rows]

    async def update(self, task_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        await self._ensure_ready()
        unknown = set(fields) - _TASK_UPDATABLE_FIELDS
        if unknown:
            raise ValueError(f"Unsupported task fields: {sorted(unknown)}")
        async with self._db.session() as session:
            row = await session.get(ResearchTaskRecord, task_id)
            if row is None:
                return None
            for key, value in fields.items():
                setattr(row, key, value)
            row.updated_at = now_ms()
            await session.commit()
            return row.to_api_dict()

    async def transition(
        self, task_id: str, from_statuses: set[str], **fields: Any
    ) -> Optional[Dict[str, Any]]:
        """Update only if the task is currently in one of ``from_statuses``.

        Returns the updated task, or None when the task is missing or its
        status changed underneath us (e.g. a cancel racing a worker start).
        """
        await self._ensure_ready()
        async with self._db.session() as session:
            row = await session.get(ResearchTaskRecord, task_id)
            if row is None or row.status not in from_statuses:
                return None
            for key, value in fields.items():
                if key not in _TASK_UPDATABLE_FIELDS:
                    raise ValueError(f"Unsupported task field: {key}")
                setattr(row, key, value)
            row.updated_at = now_ms()
            await session.commit()
            return row.to_api_dict()

    async def append_event(self, task_id: str, type_: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        await self._ensure_ready()
        async with self._append_lock:
            async with self._db.session() as session:
                current_max = (
                    await session.execute(
                        select(func.max(TaskEventRecord.seq)).where(
                            TaskEventRecord.task_id == task_id
                        )
                    )
                ).scalar()
                next_seq = int(current_max or 0) + 1
                event = TaskEventRecord(
                    task_id=task_id, seq=next_seq, type=type_, payload=payload or {}
                )
                session.add(event)
                await session.commit()
                return event.to_api_dict()

    async def list_events(
        self, task_id: str, after_seq: int = 0, limit: int = 1000
    ) -> List[Dict[str, Any]]:
        await self._ensure_ready()
        async with self._db.session() as session:
            stmt = (
                select(TaskEventRecord)
                .where(
                    TaskEventRecord.task_id == task_id,
                    TaskEventRecord.seq > after_seq,
                )
                .order_by(TaskEventRecord.seq.asc())
                .limit(limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
        return [row.to_api_dict() for row in rows]
