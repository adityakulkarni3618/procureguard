"""Playwright Browser Controller for ProcureGuard automation."""

from pathlib import Path
from typing import Optional
from playwright.async_api import Browser, BrowserContext, Page, async_playwright
from procureguard.config.settings import Settings


class BrowserController:
    """Manages Playwright browser lifecycle, contexts, and screenshot capture."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._playwright = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None

    async def start(self) -> BrowserContext:
        """Launch Chromium browser and create an isolated context."""
        if self._playwright is None:
            self._playwright = await async_playwright().start()

        self._browser = await self._playwright.chromium.launch(
            headless=self.settings.headless,
        )
        self._context = await self._browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) ProcureGuard-Agent/0.1.0",
        )
        self._context.set_default_timeout(self.settings.browser_timeout_ms)
        return self._context

    async def new_page(self) -> Page:
        """Create a new page in the active browser context."""
        if not self._context:
            await self.start()
        return await self._context.new_page()

    async def capture_screenshot(self, page: Page, path: str | Path) -> str:
        """Capture screenshot for audit trail and live monitoring."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(p), full_page=True)
        return str(p)

    async def close(self) -> None:
        """Gracefully close browser and playwright driver."""
        if self._context:
            await self._context.close()
            self._context = None
        if self._browser:
            await self._browser.close()
            self._browser = None
        if self._playwright:
            await self._playwright.stop()
            self._playwright = None
