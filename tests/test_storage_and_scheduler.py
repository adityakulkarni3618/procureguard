"""Unit tests for SQLite PersistenceStore and ProcurementScheduler."""

from pathlib import Path
import pytest
from procureguard.scheduler.runner import ProcurementScheduler
from procureguard.storage.store import PersistenceStore


def test_sqlite_run_persistence(tmp_path: Path):
    db_file = tmp_path / "test_pg.db"
    store = PersistenceStore(db_path=db_file)

    run_id = store.create_run(query="Chair", max_price=300.0, quantity=1)
    assert run_id >= 1

    matrix = [
        {"id": "PRIME-CHAIR-SAFE", "vendor_name": "Prime Store", "verdict": "SELECTED", "total_landed_cost": 163.0},
        {"id": "PRIME-CHAIR-TRAP", "vendor_name": "Prime Store", "verdict": "QUARANTINED", "total_landed_cost": 54.99},
    ]
    store.update_run(
        run_id=run_id,
        status="COMPLETED",
        winning_sku="PRIME-CHAIR-SAFE",
        winning_vendor="Prime Store",
        landed_cost=163.0,
        savings_amount=51.99,
        candidates_count=5,
        traps_blocked=1,
        evaluation_matrix=matrix,
    )

    runs = store.list_runs(limit=5)
    assert len(runs) == 1
    assert runs[0]["winning_sku"] == "PRIME-CHAIR-SAFE"
    assert runs[0]["savings_amount"] == pytest.approx(51.99)
    assert runs[0]["traps_blocked"] == 1
    assert len(runs[0]["evaluation_matrix"]) == 2


def test_watchlist_crud_lifecycle(tmp_path: Path):
    store = PersistenceStore(db_path=tmp_path / "watchlist.db")
    item_id = store.add_watchlist_item(query="Desk", max_price=350.0, quantity=1, interval_seconds=30)
    assert item_id >= 1

    due = store.get_due_watchlist_items()
    assert len(due) == 1
    assert due[0]["query"] == "Desk"

    store.mark_watchlist_executed(item_id, "DISPATCHED")
    # Immediately after execution, interval (30s) has not elapsed
    assert store.get_due_watchlist_items() == []

    assert store.set_watchlist_enabled(item_id, False) is True
    assert store.delete_watchlist_item(item_id) is True
    assert store.list_watchlist() == []


@pytest.mark.asyncio
async def test_scheduler_tick_once_dispatches_and_respects_busy(tmp_path: Path):
    store = PersistenceStore(db_path=tmp_path / "sched.db")
    store.add_watchlist_item(query="Chair", max_price=250.0, quantity=1, interval_seconds=60)
    store.add_watchlist_item(query="Keyboard", max_price=120.0, quantity=1, interval_seconds=60)

    dispatched = []

    async def mock_dispatch(q: str, max_p: float, qty: int) -> bool:
        if len(dispatched) >= 1:
            return False
        dispatched.append((q, max_p, qty))
        return True

    scheduler = ProcurementScheduler(store=store, dispatch_callback=mock_dispatch, poll_interval_seconds=1.0)
    count = await scheduler.tick_once()
    assert count == 1
    assert len(dispatched) == 1
