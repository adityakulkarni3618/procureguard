"""Background async scheduler executing recurring watchlist procurement runs."""

import asyncio
from typing import Awaitable, Callable, Optional
from procureguard.storage.store import PersistenceStore


class ProcurementScheduler:
    """Polls due watchlist entries from SQLite and dispatches unattended runs."""

    def __init__(
        self,
        store: PersistenceStore,
        dispatch_callback: Callable[[str, float, int], Awaitable[bool]],
        poll_interval_seconds: float = 5.0,
    ):
        self.store = store
        self.dispatch_callback = dispatch_callback
        self.poll_interval_seconds = poll_interval_seconds
        self.enabled: bool = False
        self._task: Optional[asyncio.Task] = None

    async def tick_once(self) -> int:
        """Check for due watchlist rules and trigger at most one active run per tick."""
        due_items = self.store.get_due_watchlist_items()
        triggered = 0
        for item in due_items:
            accepted = await self.dispatch_callback(
                item["query"],
                float(item["max_price"]),
                int(item["quantity"]),
            )
            if accepted:
                self.store.mark_watchlist_executed(item["id"], "DISPATCHED")
                triggered += 1
                # Dispatch one run per tick to preserve clear human checkout gate focus
                break
        return triggered

    async def _loop(self) -> None:
        while self.enabled:
            try:
                await self.tick_once()
            except asyncio.CancelledError:
                break
            except Exception:
                pass
            await asyncio.sleep(self.poll_interval_seconds)

    def start(self) -> None:
        """Start the background scheduler loop if not already running."""
        if self.enabled and self._task and not self._task.done():
            return
        self.enabled = True
        try:
            loop = asyncio.get_running_loop()
            self._task = loop.create_task(self._loop())
        except RuntimeError:
            self._task = None

    async def stop(self) -> None:
        """Stop the background scheduler loop gracefully."""
        self.enabled = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
