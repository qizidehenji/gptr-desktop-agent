"""Durable in-process task queue for research jobs.

Lifecycle: queued -> running -> succeeded | failed | cancelled.

What this adds over FastAPI ``BackgroundTasks``:

- task state and an append-only event log live in the database, so a client
  that disconnects can replay every event it missed (seq-based);
- cancellation (queued tasks are cancelled immediately, running tasks are
  cancelled at the asyncio level) and retry (up to ``max_attempts``);
- a budget cap (runner-reported cost above ``budget_usd`` fails the task) and
  a wall-clock timeout;
- restart recovery: queued tasks are re-enqueued, tasks that were running
  when the process died are marked failed instead of hanging forever.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Callable, Dict, Optional, Set

from .db import (
    TASK_STATUS_CANCELLED,
    TASK_STATUS_FAILED,
    TASK_STATUS_QUEUED,
    TASK_STATUS_RUNNING,
    TASK_STATUS_SUCCEEDED,
    TERMINAL_TASK_STATUSES,
    now_ms,
)
from .report_store import ReportStore
from .task_store import TaskStore

logger = logging.getLogger(__name__)

DEFAULT_TASK_TIMEOUT_S = int(os.getenv("TASK_TIMEOUT_S", "1800"))
DEFAULT_TASK_WORKERS = int(os.getenv("TASK_WORKERS", "2"))
_SUBSCRIBER_QUEUE_SIZE = 500
_MAX_EVENT_JSON_CHARS = 20000


class TaskCancelledError(Exception):
    """Raised inside a runner when the task has been cancelled."""


class BudgetExceededError(Exception):
    """Raised inside a runner when accumulated cost exceeds the budget."""


def _json_safe(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Round-trip through JSON so arbitrary runner objects can be persisted."""
    try:
        text = json.dumps(payload, ensure_ascii=False, default=str)
    except Exception:
        return {"unserializable": str(payload)[:2000]}
    if len(text) > _MAX_EVENT_JSON_CHARS:
        text = text[:_MAX_EVENT_JSON_CHARS]
        return {"truncated": True, "preview": text}
    return json.loads(text)


class TaskContext:
    """Handle passed to the runner: emit progress events and see budget/cancel."""

    def __init__(self, manager: "TaskManager", task_id: str, budget_usd: Optional[float]):
        self._manager = manager
        self.task_id = task_id
        self.budget_usd = budget_usd

    async def emit(self, type_: str, **payload: Any) -> Dict[str, Any]:
        return await self._manager.emit(self.task_id, type_, payload)

    def raise_if_cancelled(self) -> None:
        if self.task_id in self._manager._cancel_requested:
            raise TaskCancelledError(self.task_id)


class TaskManager:
    def __init__(
        self,
        runner: Callable[[Dict[str, Any], TaskContext], Any],
        *,
        store: Optional[TaskStore] = None,
        report_store: Optional[ReportStore] = None,
        workers: Optional[int] = None,
        default_timeout_s: Optional[int] = None,
    ):
        self._runner = runner
        self._store = store or TaskStore()
        self._report_store = report_store
        self._workers = max(1, int(workers or DEFAULT_TASK_WORKERS))
        self._default_timeout_s = int(default_timeout_s or DEFAULT_TASK_TIMEOUT_S)
        self._queue: asyncio.Queue[Optional[str]] = asyncio.Queue()
        self._worker_tasks: list[asyncio.Task] = []
        self._running: Dict[str, asyncio.Task] = {}
        self._subscribers: Dict[str, Set[asyncio.Queue]] = {}
        self._cancel_requested: Set[str] = set()
        self._started = False

    # Lifecycle -------------------------------------------------------------
    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        await self._recover_after_restart()
        for i in range(self._workers):
            self._worker_tasks.append(asyncio.create_task(self._worker_loop(), name=f"task-worker-{i}"))

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        # Cancel running jobs first so they persist their final state.
        handles = list(self._running.values())
        for handle in handles:
            handle.cancel()
        if handles:
            await asyncio.gather(*handles, return_exceptions=True)
        # Wake idle workers with sentinels; cancelling them directly is not
        # enough because a worker awaiting a job that swallows cancellation
        # would otherwise keep blocking on queue.get() forever.
        for _ in self._worker_tasks:
            self._queue.put_nowait(None)
        await asyncio.gather(*self._worker_tasks, return_exceptions=True)
        self._worker_tasks = []
        self._running.clear()

    async def _recover_after_restart(self) -> None:
        """Re-enqueue queued tasks; fail tasks orphaned in 'running'."""
        try:
            queued = await self._store.list(status=TASK_STATUS_QUEUED, limit=1000)
            for task in queued:
                self._queue.put_nowait(task["id"])
            orphaned = await self._store.list(status=TASK_STATUS_RUNNING, limit=1000)
            for task in orphaned:
                error = "interrupted: server restarted while the task was running"
                await self._store.update(
                    task["id"], status=TASK_STATUS_FAILED, error=error, finished_at=now_ms()
                )
                await self._record_event(
                    task["id"], "status", {"status": TASK_STATUS_FAILED, "error": error}
                )
            if queued or orphaned:
                logger.info("Recovered tasks after restart: %d queued, %d orphaned", len(queued), len(orphaned))
        except Exception:
            logger.exception("Task recovery after restart failed")

    # Public API ------------------------------------------------------------
    async def submit(self, query: str, **kwargs: Any) -> Dict[str, Any]:
        task = await self._store.create(query, **kwargs)
        await self._record_event(task["id"], "status", {"status": TASK_STATUS_QUEUED, "progress": 0.0})
        self._queue.put_nowait(task["id"])
        return task

    async def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        return await self._store.get(task_id)

    async def list_tasks(self, status: Optional[str] = None, limit: int = 100) -> list[Dict[str, Any]]:
        return await self._store.list(status=status, limit=limit)

    async def events(self, task_id: str, after_seq: int = 0, limit: int = 1000) -> list[Dict[str, Any]]:
        return await self._store.list_events(task_id, after_seq=after_seq, limit=limit)

    async def cancel(self, task_id: str) -> Optional[Dict[str, Any]]:
        task = await self._store.get(task_id)
        if task is None:
            return None
        if task["status"] in TERMINAL_TASK_STATUSES:
            return task

        self._cancel_requested.add(task_id)
        # Queued (not yet picked up): cancel directly.
        cancelled = await self._store.transition(
            task_id,
            {TASK_STATUS_QUEUED},
            status=TASK_STATUS_CANCELLED,
            finished_at=now_ms(),
        )
        if cancelled is not None:
            await self._record_event(task_id, "status", {"status": TASK_STATUS_CANCELLED})
            return cancelled

        # Running in this process: cancel its asyncio task and wait for cleanup.
        handle = self._running.get(task_id)
        if handle is not None:
            handle.cancel()
            await asyncio.gather(handle, return_exceptions=True)
            return await self._store.get(task_id)

        # Running but no local handle (edge case): mark cancelled directly.
        cancelled = await self._store.transition(
            task_id,
            {TASK_STATUS_RUNNING},
            status=TASK_STATUS_CANCELLED,
            finished_at=now_ms(),
        )
        if cancelled is not None:
            await self._record_event(task_id, "status", {"status": TASK_STATUS_CANCELLED})
        return cancelled or await self._store.get(task_id)

    async def retry(self, task_id: str) -> Dict[str, Any]:
        task = await self._store.get(task_id)
        if task is None:
            raise KeyError(task_id)
        if task["status"] not in {TASK_STATUS_FAILED, TASK_STATUS_CANCELLED}:
            raise ValueError(f"Only failed or cancelled tasks can be retried (status={task['status']})")
        if int(task["attempts"] or 0) >= int(task["max_attempts"] or 1):
            raise ValueError(
                f"max_attempts reached ({task['attempts']}/{task['max_attempts']})"
            )
        requeued = await self._store.transition(
            task_id,
            {TASK_STATUS_FAILED, TASK_STATUS_CANCELLED},
            status=TASK_STATUS_QUEUED,
            error=None,
            stage=None,
            progress=0.0,
            started_at=None,
            finished_at=None,
        )
        if requeued is None:
            raise ValueError("Task state changed before it could be retried")
        self._cancel_requested.discard(task_id)
        await self._record_event(task_id, "status", {"status": TASK_STATUS_QUEUED, "retry": True})
        self._queue.put_nowait(task_id)
        return requeued

    # Subscriptions ---------------------------------------------------------
    def subscribe(self, task_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_SIZE)
        self._subscribers.setdefault(task_id, set()).add(q)
        return q

    def unsubscribe(self, task_id: str, q: asyncio.Queue) -> None:
        subs = self._subscribers.get(task_id)
        if subs and q in subs:
            subs.discard(q)
            if not subs:
                self._subscribers.pop(task_id, None)

    # Events ----------------------------------------------------------------
    async def emit(self, task_id: str, type_: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Persist an event, broadcast it, and derive task-row updates."""
        safe = _json_safe(payload)
        if type_ == "stage":
            await self._store.update(
                task_id,
                stage=safe.get("stage"),
                progress=safe.get("progress", 0.0),
            )
        elif type_ == "cost":
            await self._store.update(
                task_id,
                cost_usd=float(safe.get("cost_usd", 0.0)),
                step_costs=safe.get("step_costs") or {},
            )
        event = await self._record_event(task_id, type_, safe)
        task = await self._store.get(task_id)
        if type_ == "cost" and task and task.get("budget_usd") is not None:
            budget = float(task["budget_usd"])
            cost = float(safe.get("cost_usd", 0.0))
            if cost > budget:
                raise BudgetExceededError(f"cost ${cost:.4f} exceeded budget ${budget:.4f}")
        return event

    async def _record_event(self, task_id: str, type_: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        event = await self._store.append_event(task_id, type_, payload)
        for q in list(self._subscribers.get(task_id, ())):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                # Drop the oldest buffered event for a slow subscriber.
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except Exception:
                    pass
        return event

    # Workers ---------------------------------------------------------------
    async def _worker_loop(self) -> None:
        while True:
            task_id = await self._queue.get()
            try:
                if task_id is None:  # shutdown sentinel from stop()
                    return
                await self._process(task_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled error while processing task %s", task_id)
            finally:
                self._queue.task_done()

    async def _process(self, task_id: str) -> None:
        task = await self._store.get(task_id)
        if task is None or task["status"] != TASK_STATUS_QUEUED:
            return
        claimed = await self._store.transition(
            task_id,
            {TASK_STATUS_QUEUED},
            status=TASK_STATUS_RUNNING,
            stage="starting",
            progress=0.05,
            error=None,
            started_at=now_ms(),
            attempts=int(task.get("attempts") or 0) + 1,
        )
        if claimed is None:
            return
        # Register the handle BEFORE any further await so cancel() always finds
        # it for a task whose DB status is already 'running' (otherwise cancel
        # could hit its fallback path while the job still runs unchecked).
        handle = asyncio.create_task(self._execute(task_id, claimed), name=f"research-task-{task_id}")
        self._running[task_id] = handle
        try:
            await handle
        finally:
            self._running.pop(task_id, None)
            self._cancel_requested.discard(task_id)

    async def _execute(self, task_id: str, task: Dict[str, Any]) -> None:
        timeout_s = task.get("timeout_s") or self._default_timeout_s
        ctx = TaskContext(self, task_id, task.get("budget_usd"))
        await self._record_event(
            task_id,
            "status",
            {"status": TASK_STATUS_RUNNING, "progress": 0.05, "attempt": task.get("attempts", 1)},
        )
        try:
            result = await asyncio.wait_for(self._runner(task, ctx), timeout=timeout_s)
        except asyncio.CancelledError:
            await self._mark_cancelled(task_id)
            return
        except TaskCancelledError:
            await self._mark_cancelled(task_id)
        except BudgetExceededError as exc:
            await self._mark_failed(task_id, f"{type(exc).__name__}: {exc}")
        except asyncio.TimeoutError:
            await self._mark_failed(task_id, f"timeout after {timeout_s}s")
        except Exception as exc:
            logger.exception("Research task %s failed", task_id)
            await self._mark_failed(task_id, f"{type(exc).__name__}: {exc}")
        else:
            await self._mark_succeeded(task_id, task, result or {})

    async def _mark_succeeded(self, task_id: str, task: Dict[str, Any], result: Dict[str, Any]) -> None:
        current = await self._store.get(task_id)
        if current is None or current["status"] != TASK_STATUS_RUNNING:
            logger.info("Task %s is already closed (%s); result discarded", task_id, current and current["status"])
            return
        report_text = result.get("report") or ""
        report_id = result.get("report_id") or task_id
        if self._report_store is not None and report_text:
            try:
                await self._report_store.upsert_report(
                    report_id,
                    {
                        "id": report_id,
                        "question": task["query"],
                        "answer": report_text,
                        "orderedData": [],
                        "chatMessages": [],
                        "timestamp": now_ms(),
                    },
                )
            except Exception:
                logger.exception("Failed to persist report for task %s", task_id)
        # Record the terminal event before flipping the DB status: anyone who
        # observes a terminal status via GET /api/tasks can then be sure the
        # event log already ends with it (no half-written state).
        await self._record_event(
            task_id,
            "status",
            {
                "status": TASK_STATUS_SUCCEEDED,
                "progress": 1.0,
                "stage": "completed",
                "report_id": report_id if report_text else None,
            },
        )
        await self._store.update(
            task_id,
            status=TASK_STATUS_SUCCEEDED,
            result_report_id=report_id if report_text else None,
            stage="completed",
            progress=1.0,
            sources=result.get("sources") or [],
            cost_usd=float(result.get("cost_usd") or 0.0),
            step_costs=result.get("step_costs") or {},
            fact_check=result.get("fact_check"),
            finished_at=now_ms(),
        )

    async def _mark_failed(self, task_id: str, error: str) -> None:
        current = await self._store.get(task_id)
        if current is None or current["status"] != TASK_STATUS_RUNNING:
            logger.info("Task %s is already closed (%s); failure %r not recorded", task_id, current and current["status"], error)
            return
        await self._record_event(task_id, "status", {"status": TASK_STATUS_FAILED, "error": error})
        await self._store.update(
            task_id, status=TASK_STATUS_FAILED, error=error, finished_at=now_ms()
        )

    async def _mark_cancelled(self, task_id: str) -> None:
        task = await self._store.get(task_id)
        if task is None or task["status"] in TERMINAL_TASK_STATUSES:
            return
        await self._record_event(task_id, "status", {"status": TASK_STATUS_CANCELLED})
        await self._store.update(
            task_id, status=TASK_STATUS_CANCELLED, stage="cancelled", finished_at=now_ms()
        )
