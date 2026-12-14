"""Storage layer + durable task engine tests (no network, tmp SQLite)."""

import asyncio
import json
import time

import pytest

from backend.server.db import Database
from backend.server.report_store import ReportStore
from backend.server.task_manager import TaskManager
from backend.server.task_store import TaskStore


@pytest.fixture
async def db(tmp_path):
    """Per-test SQLite database; disposed so aiosqlite worker threads exit."""
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    yield database
    await database.dispose()


async def wait_for_status(manager, task_id, statuses, timeout=5.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = await manager.get(task_id)
        if last and last["status"] in statuses:
            return last
        await asyncio.sleep(0.02)
    raise AssertionError(f"task {task_id} never reached {statuses}; last={last}")


# ---------------------------------------------------------------------------
# ReportStore (R1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_report_store_roundtrip(db):
    store = ReportStore(database=db)

    await store.upsert_report(
        "r1",
        {
            "id": "r1",
            "question": "What is X?",
            "answer": "X is Y.",
            "orderedData": [{"type": "question", "content": "What is X?"}],
            "chatMessages": [{"role": "user", "content": "hi"}],
            "timestamp": 123,
            "brief": {"summary": "short"},
        },
    )

    report = await store.get_report("r1")
    assert report["question"] == "What is X?"
    assert report["answer"] == "X is Y."
    assert report["orderedData"][0]["content"] == "What is X?"
    assert report["chatMessages"][0]["role"] == "user"
    assert report["timestamp"] == 123
    assert report["brief"] == {"summary": "short"}

    # Update keeps the row, merges new fields and timestamp.
    await store.upsert_report("r1", {**report, "answer": "X is Z.", "chatMessages": report["chatMessages"] + [{"role": "assistant", "content": "hello"}]})
    updated = await store.get_report("r1")
    assert updated["answer"] == "X is Z."
    assert len(updated["chatMessages"]) == 2

    assert [r["id"] for r in await store.list_reports()] == ["r1"]
    assert await store.list_reports(["r1"]) == [updated]
    assert await store.list_reports(["missing"]) == []

    assert await store.delete_report("r1") is True
    assert await store.get_report("r1") is None
    assert await store.delete_report("r1") is False


@pytest.mark.asyncio
async def test_report_store_imports_legacy_json_once(tmp_path, db):
    legacy = tmp_path / "reports.json"
    legacy.write_text(
        json.dumps(
            {
                "old1": {"id": "old1", "question": "q", "answer": "a", "orderedData": [], "chatMessages": [], "timestamp": 1},
                "old2": {"id": "old2", "question": "q2", "answer": "a2"},
            }
        ),
        encoding="utf-8",
    )
    store = ReportStore(legacy_json_path=legacy, database=db)

    reports = await store.list_reports()
    assert {r["id"] for r in reports} == {"old1", "old2"}
    assert (await store.get_report("old2"))["question"] == "q2"

    # A later upsert wins; a second store instance must not re-import/overwrite.
    await store.upsert_report("old1", {"id": "old1", "question": "new", "answer": "new-a"})
    again = ReportStore(legacy_json_path=legacy, database=db)
    assert (await again.get_report("old1"))["question"] == "new"


# ---------------------------------------------------------------------------
# Task engine (R2 + R7)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_runs_and_persists_report_and_events(db):
    report_store = ReportStore(database=db)
    manager = TaskManager(
        _successful_runner,
        store=TaskStore(database=db),
        report_store=report_store,
        workers=1,
    )
    await manager.start()
    try:
        task = await manager.submit("Why is the sky blue?", budget_usd=1.0)
        assert task["status"] == "queued"

        done = await wait_for_status(manager, task["id"], {"succeeded"})
        assert done["report_id"] is None  # field name in API payload
        assert done["result_report_id"] == task["id"]
        assert done["progress"] == 1.0
        assert done["attempts"] == 1
        assert done["cost_usd"] == pytest.approx(0.12)
        assert done["step_costs"] == {"research": 0.12}
        assert done["sources"] == ["https://example.com/a"]

        report = await report_store.get_report(task["id"])
        assert report["answer"] == "FINAL REPORT"
        assert report["question"] == "Why is the sky blue?"

        events = await manager.events(task["id"])
        seqs = [e["seq"] for e in events]
        assert seqs == sorted(seqs) and seqs == list(range(1, len(events) + 1))
        assert [e["type"] for e in events][0] == "status"
        assert events[-1]["type"] == "status"
        assert events[-1]["payload"]["status"] == "succeeded"
        assert any(e["type"] == "stage" for e in events)
        assert any(e["type"] == "cost" for e in events)

        # Replay from a cursor returns only newer events.
        tail = await manager.events(task["id"], after_seq=events[-2]["seq"])
        assert [e["seq"] for e in tail] == [events[-1]["seq"]]
    finally:
        await manager.stop()


async def _successful_runner(task, ctx):
    await ctx.emit("stage", stage="research", progress=0.1)
    await ctx.emit("cost", cost_usd=0.12, step_costs={"research": 0.12})
    await ctx.emit("stage", stage="writing", progress=0.75)
    return {
        "report": "FINAL REPORT",
        "sources": ["https://example.com/a"],
        "cost_usd": 0.12,
        "step_costs": {"research": 0.12},
    }


@pytest.mark.asyncio
async def test_task_config_is_exposed_to_runner(db):
    manager = TaskManager(_successful_runner, store=TaskStore(database=db), workers=1)
    task = await manager.submit("cfg", config={"fact_check": False, "headers": {"X-Test": "1"}})
    got = await manager.get(task["id"])
    assert got["config"]["fact_check"] is False
    assert got["config"]["headers"] == {"X-Test": "1"}
    await manager.stop()


@pytest.mark.asyncio
async def test_cancel_queued_task(db):
    gate = asyncio.Event()

    async def blocking_runner(task, ctx):
        await gate.wait()
        return {"report": "late"}

    manager = TaskManager(blocking_runner, store=TaskStore(database=db), workers=1)
    await manager.start()
    try:
        first = await manager.submit("first")
        second = await manager.submit("second")  # stays queued behind the single worker

        cancelled = await manager.cancel(second["id"])
        assert cancelled["status"] == "cancelled"
        assert (await manager.get(second["id"]))["status"] == "cancelled"

        gate.set()
        await wait_for_status(manager, first["id"], {"succeeded"})
        # Cancelled task never ran.
        assert (await manager.get(second["id"]))["attempts"] == 0
        events = await manager.events(second["id"])
        assert events[-1]["payload"]["status"] == "cancelled"
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_cancel_running_task(db):
    started = asyncio.Event()

    async def slow_runner(task, ctx):
        started.set()
        if task["query"] == "slow":
            await asyncio.sleep(60)
        return {"report": "ok"}

    manager = TaskManager(slow_runner, store=TaskStore(database=db), workers=1)
    await manager.start()
    try:
        task = await manager.submit("slow")
        await asyncio.wait_for(started.wait(), timeout=3)
        assert (await manager.get(task["id"]))["status"] == "running"

        cancelled = await manager.cancel(task["id"])
        assert cancelled["status"] == "cancelled"
        assert cancelled["finished_at"] is not None

        # Worker is freed and can take the next task.
        follow = await manager.submit("after cancel")
        done = await wait_for_status(manager, follow["id"], {"succeeded"})
        assert done["result_report_id"] == follow["id"]
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_failed_task_can_be_retried_until_max_attempts(db):
    calls = {"n": 0}

    async def flaky_runner(task, ctx):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return {"report": "recovered"}

    manager = TaskManager(flaky_runner, store=TaskStore(database=db), workers=1)
    await manager.start()
    try:
        task = await manager.submit("flaky", max_attempts=2)
        failed = await wait_for_status(manager, task["id"], {"failed"})
        assert "RuntimeError: boom" in failed["error"]

        retried = await manager.retry(task["id"])
        assert retried["status"] == "queued"
        assert retried["error"] is None

        done = await wait_for_status(manager, task["id"], {"succeeded"})
        assert done["attempts"] == 2

        with pytest.raises(ValueError):
            await manager.retry(task["id"])  # already succeeded

        # A task with no retry budget left refuses retry.
        calls["n"] = 0

        async def always_fails(task, ctx):
            raise RuntimeError("nope")

        manager._runner = always_fails
        other = await manager.submit("fail forever", max_attempts=1)
        await wait_for_status(manager, other["id"], {"failed"})
        with pytest.raises(ValueError):
            await manager.retry(other["id"])
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_budget_exceeded_fails_task(db):

    async def expensive_runner(task, ctx):
        await ctx.emit("cost", cost_usd=0.5, step_costs={"a": 0.5})
        await ctx.emit("cost", cost_usd=2.5, step_costs={"a": 1.5, "b": 1.0})
        return {"report": "should not finish"}

    manager = TaskManager(expensive_runner, store=TaskStore(database=db), workers=1)
    await manager.start()
    try:
        task = await manager.submit("expensive", budget_usd=1.0)
        failed = await wait_for_status(manager, task["id"], {"failed"})
        assert "BudgetExceededError" in failed["error"]
        assert failed["cost_usd"] == pytest.approx(2.5)
        assert failed["result_report_id"] is None
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_timeout_fails_task(db):

    async def hangs(task, ctx):
        await asyncio.sleep(30)

    manager = TaskManager(hangs, store=TaskStore(database=db), workers=1)
    await manager.start()
    try:
        task = await manager.submit("hanger", timeout_s=1)
        failed = await wait_for_status(manager, task["id"], {"failed"}, timeout=5.0)
        assert "timeout after 1s" in failed["error"]
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_subscribers_receive_live_events(db):
    manager = TaskManager(_successful_runner, store=TaskStore(database=db), workers=1)
    await manager.start()
    try:
        task = await manager.submit("live")
        queue = manager.subscribe(task["id"])
        received = []
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            received.append(event)
            if event["type"] == "status" and event["payload"].get("status") == "succeeded":
                break
        assert received and received[-1]["payload"].get("status") == "succeeded"
        assert [e["seq"] for e in received] == sorted(e["seq"] for e in received)
        manager.unsubscribe(task["id"], queue)
        assert task["id"] not in manager._subscribers
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_late_runner_result_cannot_overwrite_cancelled_task(db):
    """Race guard: cancel() flips a running task while the runner is still alive."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def runner(task, ctx):
        started.set()
        await release.wait()
        ctx.raise_if_cancelled()  # raises TaskCancelledError after the flip
        return {"report": "should not persist"}

    report_store = ReportStore(database=db)
    manager = TaskManager(runner, store=TaskStore(database=db), report_store=report_store, workers=1)
    await manager.start()
    try:
        task = await manager.submit("race")
        await asyncio.wait_for(started.wait(), timeout=3)

        # Simulate cancel()'s fallback for a running task: flag + cancel state.
        manager._cancel_requested.add(task["id"])
        await manager._mark_cancelled(task["id"])
        release.set()
        await asyncio.sleep(0.3)

        final = await manager.get(task["id"])
        assert final["status"] == "cancelled"
        assert final["result_report_id"] is None
        assert await report_store.get_report(task["id"]) is None
        events = await manager.events(task["id"])
        assert events[-1]["payload"]["status"] == "cancelled"
    finally:
        release.set()
        await manager.stop()


@pytest.mark.asyncio
async def test_restart_recovery_requeues_queued_and_fails_orphaned(db):
    store = TaskStore(database=db)
    queued = await store.create("still queued")
    orphaned = await store.create("was running")
    await store.update(orphaned["id"], status="running", started_at=1)

    ran = []

    async def runner(task, ctx):
        ran.append(task["query"])
        return {"report": "ok"}

    manager = TaskManager(runner, store=store, workers=1)
    await manager.start()
    try:
        done = await wait_for_status(manager, queued["id"], {"succeeded"})
        assert done["result_report_id"] == queued["id"]
        failed = await wait_for_status(manager, orphaned["id"], {"failed"})
        assert "restarted" in failed["error"]
        assert ran == ["still queued"]
    finally:
        await manager.stop()
