"""Report persistence backed by the async database (see db.py).

The public API is unchanged from the old JSON-file implementation
(list_reports / get_report / upsert_report / delete_report) so existing
routes keep working. If a legacy ``reports.json`` file exists it is
imported once on first use.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import select

from .db import Database, ReportRecord, default_db, now_ms

logger = logging.getLogger(__name__)


def _record_fields_from_report(report: Dict[str, Any]) -> Dict[str, Any]:
    """Map the API's camelCase report dict onto ReportRecord columns."""
    fields: Dict[str, Any] = {
        "question": report.get("question"),
        "answer": report.get("answer"),
        "brief": report.get("brief") if isinstance(report.get("brief"), dict) else None,
        "ordered_data": report.get("orderedData") or report.get("ordered_data") or [],
        "chat_messages": report.get("chatMessages") or report.get("chat_messages") or [],
    }
    timestamp = report.get("timestamp")
    if isinstance(timestamp, int):
        fields["timestamp"] = timestamp
    return fields


class ReportStore:
    """Database-backed report store with one-time legacy JSON import."""

    def __init__(
        self,
        legacy_json_path: Optional[Path | str] = None,
        database: Optional[Database] = None,
    ):
        self._db = database or default_db
        self._legacy_path = Path(legacy_json_path) if legacy_json_path else None
        self._ready = False
        self._init_lock = asyncio.Lock()

    async def _ensure_ready(self) -> None:
        if self._ready:
            return
        async with self._init_lock:
            if self._ready:
                return
            await self._db.create_all()
            await self._import_legacy_json()
            self._ready = True

    async def _import_legacy_json(self) -> None:
        if not self._legacy_path or not self._legacy_path.exists():
            return
        try:
            raw = json.loads(self._legacy_path.read_text(encoding="utf-8"))
        except Exception as exc:  # corrupt legacy file must not block startup
            logger.warning("Legacy report file %s could not be parsed: %s", self._legacy_path, exc)
            return
        if not isinstance(raw, dict) or not raw:
            return
        imported = 0
        async with self._db.session() as session:
            existing_ids = set(
                (await session.execute(select(ReportRecord.id))).scalars().all()
            )
            for report_id, report in raw.items():
                if not isinstance(report, dict) or str(report.get("id") or report_id) in existing_ids:
                    continue
                fields = _record_fields_from_report(report)
                session.add(
                    ReportRecord(
                        id=str(report.get("id") or report_id),
                        question=fields["question"],
                        answer=fields["answer"],
                        brief=fields["brief"],
                        ordered_data=fields["ordered_data"],
                        chat_messages=fields["chat_messages"],
                        timestamp=fields.get("timestamp", now_ms()),
                    )
                )
                imported += 1
            await session.commit()
        if imported:
            logger.info("Imported %d legacy report(s) from %s", imported, self._legacy_path)

    async def list_reports(self, report_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        await self._ensure_ready()
        async with self._db.session() as session:
            stmt = select(ReportRecord).order_by(ReportRecord.created_at.asc())
            if report_ids is not None:
                if not report_ids:
                    return []
                stmt = stmt.where(ReportRecord.id.in_(report_ids))
            rows = (await session.execute(stmt)).scalars().all()
        return [row.to_api_dict() for row in rows]

    async def get_report(self, report_id: str) -> Optional[Dict[str, Any]]:
        await self._ensure_ready()
        async with self._db.session() as session:
            row = await session.get(ReportRecord, report_id)
            return row.to_api_dict() if row is not None else None

    async def upsert_report(self, report_id: str, report: Dict[str, Any]) -> None:
        await self._ensure_ready()
        fields = _record_fields_from_report(report)
        now = now_ms()
        async with self._db.session() as session:
            row = await session.get(ReportRecord, report_id)
            if row is None:
                row = ReportRecord(
                    id=report_id,
                    question=fields["question"],
                    answer=fields["answer"],
                    brief=fields["brief"],
                    ordered_data=fields["ordered_data"],
                    chat_messages=fields["chat_messages"],
                    timestamp=fields.get("timestamp", now),
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            else:
                row.question = fields["question"]
                row.answer = fields["answer"]
                row.brief = fields["brief"]
                row.ordered_data = fields["ordered_data"]
                row.chat_messages = fields["chat_messages"]
                if "timestamp" in fields:
                    row.timestamp = fields["timestamp"]
                row.updated_at = now
            await session.commit()

    async def delete_report(self, report_id: str) -> bool:
        await self._ensure_ready()
        async with self._db.session() as session:
            row = await session.get(ReportRecord, report_id)
            if row is None:
                return False
            await session.delete(row)
            await session.commit()
            return True
