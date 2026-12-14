"""Adapter: run GPTResearcher inside the durable task queue.

Progress that gpt-researcher streams to a WebSocket is forwarded through
``TaskEventSocket`` into the task event log instead. The runner reports
stages (research -> writing -> finalizing) and cost checkpoints so the task
manager can enforce the budget cap.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

from gpt_researcher import GPTResearcher
from gpt_researcher.utils.enum import ReportType, Tone

from .task_manager import BudgetExceededError, TaskContext

logger = logging.getLogger(__name__)

_MAX_OUTPUT_CHARS = 4000


def _resolve_tone(value: Any) -> Tone:
    if isinstance(value, Tone):
        return value
    if not value:
        return Tone.Objective
    try:
        return Tone[value]
    except KeyError:
        pass
    for tone in Tone:
        if tone.value == value:
            return tone
    return Tone.Objective


class TaskEventSocket:
    """WebSocket-like adapter: every researcher message becomes a task event."""

    def __init__(self, ctx: TaskContext):
        self._ctx = ctx

    async def send_json(self, data: Dict[str, Any]) -> None:
        kind = data.get("type") or "log"
        output = data.get("output")
        if isinstance(output, str) and len(output) > _MAX_OUTPUT_CHARS:
            output = output[:_MAX_OUTPUT_CHARS] + "…"
        payload: Dict[str, Any] = {
            "kind": kind,
            "content": data.get("content"),
            "output": output,
        }
        metadata = data.get("metadata")
        if metadata not in (None, {}, []):
            payload["metadata"] = metadata
        await self._ctx.emit("log", **payload)

    async def send_text(self, text: str) -> None:
        await self._ctx.emit("log", kind="text", output=str(text)[:_MAX_OUTPUT_CHARS])


async def run_research_task(task: Dict[str, Any], ctx: TaskContext) -> Dict[str, Any]:
    """Execute one research task and return its result payload."""
    query = task["query"]
    report_type = task.get("report_type") or ReportType.ResearchReport.value
    report_source = task.get("report_source") or "web"
    config: Dict[str, Any] = task.get("config") or {}

    await ctx.emit("stage", stage="research", progress=0.1)
    researcher = GPTResearcher(
        query=query,
        report_type=report_type,
        report_source=report_source,
        tone=_resolve_tone(task.get("tone")),
        source_urls=config.get("source_urls") or None,
        document_urls=config.get("document_urls") or None,
        query_domains=config.get("query_domains") or [],
        config_path=config.get("config_path") or os.environ.get("CONFIG_PATH", "default"),
        websocket=TaskEventSocket(ctx),
        headers=config.get("headers") or None,
    )

    ctx.raise_if_cancelled()
    await researcher.conduct_research()
    await ctx.emit("sources", urls=researcher.get_source_urls())
    await ctx.emit(
        "cost",
        cost_usd=float(researcher.get_costs() or 0.0),
        step_costs=researcher.get_step_costs() or {},
    )

    ctx.raise_if_cancelled()
    await ctx.emit("stage", stage="writing", progress=0.75)
    report = await researcher.write_report()
    await ctx.emit(
        "cost",
        cost_usd=float(researcher.get_costs() or 0.0),
        step_costs=researcher.get_step_costs() or {},
    )

    fact_check = None
    if config.get("fact_check", True):
        await ctx.emit("stage", stage="fact_checking", progress=0.9)
        try:
            fact_check = await researcher.verify_citations(report)
        except BudgetExceededError:
            raise
        except Exception as exc:  # verification must never lose a finished report
            logger.exception("Citation verification failed for task")
            await ctx.emit("log", kind="fact_check_error", output=f"{type(exc).__name__}: {exc}"[:400])
        if fact_check:
            await ctx.emit(
                "cost",
                cost_usd=float(researcher.get_costs() or 0.0),
                step_costs=researcher.get_step_costs() or {},
            )
            await ctx.emit("fact_check", summary=fact_check["summary"])

    await ctx.emit("stage", stage="finalizing", progress=0.95)
    return {
        "report": str(report),
        "sources": researcher.get_source_urls(),
        "cost_usd": float(researcher.get_costs() or 0.0),
        "step_costs": researcher.get_step_costs() or {},
        "fact_check": fact_check,
    }
