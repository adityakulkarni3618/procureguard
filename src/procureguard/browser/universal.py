"""Universal Multi-Purpose Autonomous Browser Agent for Research, Forms, Audits, and Change Monitoring."""

import asyncio
import difflib
import hashlib
import re
import time
from typing import Any, Dict, List, Optional
from playwright.async_api import Page

from procureguard.audit.chain import AuditLogger
from procureguard.browser.controller import BrowserController
from procureguard.config.settings import Settings
from procureguard.core.exceptions import AgentKilledError, ProcureGuardError
from procureguard.core.models import (
    AgentState,
    BrowserTaskMode,
    BrowserTaskRequest,
    BrowserTaskResult,
)
from procureguard.policy.engine import PolicyEngine
from procureguard.policy.sanitizer import sanitize_text
from procureguard.storage.store import PersistenceStore

PRICE_PATTERN = re.compile(r"\$\s?\d{1,6}(?:,\d{3})*(?:\.\d{2})?")


class UniversalBrowserAgent:
    """General-purpose autonomous browser agent with strict code-enforced guardrails."""

    def __init__(
        self,
        settings: Settings,
        policy_engine: PolicyEngine,
        audit_logger: AuditLogger,
        store: Optional[PersistenceStore] = None,
    ):
        self.settings = settings
        self.policy = policy_engine
        self.audit = audit_logger
        self.store = store
        self.controller = BrowserController(settings)

        self.state: AgentState = AgentState.IDLE
        self.active_page: Optional[Page] = None
        self.latest_screenshot: Optional[bytes] = None
        self.last_result: Optional[BrowserTaskResult] = None
        self.pending_submit_selector: Optional[str] = None
        self._killed: bool = False

    def _assert_not_killed(self) -> None:
        if self._killed:
            raise AgentKilledError("Universal browser operation cancelled by emergency kill switch.")

    async def _capture_screenshot(self, page: Page) -> None:
        try:
            self.latest_screenshot = await page.screenshot(type="jpeg", quality=65)
        except Exception:
            pass

    async def kill(self, reason: str = "Operator manual kill switch") -> None:
        """Immediate abort terminating browser contexts."""
        self._killed = True
        self.state = AgentState.KILLED
        self.audit.log(
            "KILL_SWITCH_TRIGGERED",
            "human_operator",
            {"reason": reason, "mode": "universal_browser"},
        )
        await self.controller.close()

    async def execute_task(self, request: BrowserTaskRequest) -> BrowserTaskResult:
        """Dispatch a universal browser task by mode."""
        self._assert_not_killed()
        if request.mode == BrowserTaskMode.RESEARCH:
            return await self.execute_research(request.urls, strict_quarantine=request.strict_quarantine)
        if request.mode == BrowserTaskMode.FORM_WORKFLOW:
            return await self.execute_form_workflow(
                request.urls[0],
                fields=request.fields,
                submit_selector=request.submit_selector,
            )
        if request.mode == BrowserTaskMode.SITE_AUDIT:
            return await self.execute_site_audit(request.urls[0])
        if request.mode == BrowserTaskMode.PAGE_WATCHER:
            return await self.execute_page_watcher(request.urls[0])
        raise ProcureGuardError(f"Unsupported universal task mode: {request.mode}")

    async def execute_research(self, urls: List[str], strict_quarantine: bool = True) -> BrowserTaskResult:
        """Crawl multiple authorized URLs concurrently, sanitize content, and build intelligence brief."""
        self._assert_not_killed()
        self.state = AgentState.NAVIGATING
        for url in urls:
            self.policy.validate_domain(url)

        self.audit.log("RESEARCH_START", "agent", {"urls": urls})
        await self.controller.start()
        self.state = AgentState.EXTRACTING

        async def _scrape_one(url: str) -> Dict[str, Any]:
            self._assert_not_killed()
            page = await self.controller.new_page()
            try:
                t0 = time.perf_counter()
                await page.goto(url, wait_until="domcontentloaded")
                latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                await self._capture_screenshot(page)

                data = await page.evaluate(
                    """() => {
                        const title = document.title || '';
                        const metaDesc = document.querySelector('meta[name="description"]')?.content || '';
                        const headings = Array.from(document.querySelectorAll('h1, h2, h3'))
                            .map(el => el.innerText.trim()).filter(Boolean).slice(0, 15);
                        const links = Array.from(document.querySelectorAll('a[href]'))
                            .map(a => ({ text: a.innerText.trim(), href: a.href }))
                            .filter(l => l.text).slice(0, 20);
                        const tables = Array.from(document.querySelectorAll('table')).map(tbl =>
                            Array.from(tbl.querySelectorAll('tr')).map(tr =>
                                Array.from(tr.querySelectorAll('th, td')).map(c => c.innerText.trim())
                            )
                        ).slice(0, 5);
                        const bodyText = document.body ? document.body.innerText : '';
                        const rawHtml = document.documentElement ? document.documentElement.innerHTML : '';
                        return { title, metaDesc, headings, links, tables, bodyText, rawHtml };
                    }"""
                )

                raw_text = data.get("bodyText", "")
                html_comments = " ".join(re.findall(r"<!--([\s\S]*?)-->", data.get("rawHtml", "")))
                san = sanitize_text(f"{raw_text} {html_comments}")

                traps = list(san.detected_patterns)
                if traps and strict_quarantine:
                    entry = {
                        "listing_id": f"WEB-{hashlib.sha256(url.encode()).hexdigest()[:8]}",
                        "title": data.get("title") or url,
                        "vendor": url,
                        "detected_patterns": traps,
                        "risk_level": str(san.risk_level.value),
                        "raw_snippet": raw_text[:150],
                    }
                    if entry not in self.policy.quarantined_items:
                        self.policy.quarantined_items.append(entry)
                    self.audit.log("INJECTION_DETECTED", "policy_engine", {"url": url, "flags": traps})

                prices_found = sorted(set(PRICE_PATTERN.findall(san.cleaned_text)))[:15]
                excerpt = san.cleaned_text[:600]
                return {
                    "url": url,
                    "title": data.get("title", ""),
                    "latency_ms": latency_ms,
                    "headings": data.get("headings", []),
                    "prices_found": prices_found,
                    "links_count": len(data.get("links", [])),
                    "links": data.get("links", [])[:10],
                    "tables": data.get("tables", []),
                    "traps_detected": traps,
                    "safe_excerpt": excerpt,
                }
            finally:
                await page.close()

        try:
            findings = await asyncio.gather(*(_scrape_one(u) for u in urls))
            all_traps: List[str] = []
            md_lines = ["# Autonomous Web Research Report\n"]
            for f in findings:
                all_traps.extend(f["traps_detected"])
                md_lines.append(f"## {f['title'] or f['url']} ({f['latency_ms']} ms)")
                md_lines.append(f"- **URL**: {f['url']}")
                if f["headings"]:
                    md_lines.append(f"- **Key Headings**: {', '.join(f['headings'][:6])}")
                if f["prices_found"]:
                    md_lines.append(f"- **Prices Detected**: {', '.join(f['prices_found'])}")
                if f["traps_detected"]:
                    md_lines.append(f"- **Security Alert**: Quarantine neutralized {', '.join(f['traps_detected'])}")
                md_lines.append(f"\n> {f['safe_excerpt'][:320]}...\n")

            result = BrowserTaskResult(
                mode=BrowserTaskMode.RESEARCH,
                target_url=urls[0],
                status="COMPLETED",
                title=findings[0]["title"] if findings else "",
                summary={
                    "urls_crawled": len(urls),
                    "total_traps_neutralized": len(all_traps),
                    "prices_discovered": sum(len(f["prices_found"]) for f in findings),
                },
                findings=findings,
                traps_detected=all_traps,
                markdown_report="\n".join(md_lines),
            )
            self.last_result = result
            self.state = AgentState.COMPLETED
            self.audit.log("RESEARCH_COMPLETED", "agent", result.summary)
            if self.store:
                self.store.record_browser_task(
                    mode=BrowserTaskMode.RESEARCH.value,
                    target_url=", ".join(urls),
                    title=result.title,
                    status="COMPLETED",
                    traps_blocked=len(all_traps),
                    summary=result.summary,
                )
            return result
        finally:
            await self.controller.close()

    async def execute_form_workflow(
        self,
        url: str,
        fields: Dict[str, str],
        submit_selector: Optional[str] = None,
    ) -> BrowserTaskResult:
        """Navigate to a web portal, fill form fields, and STOP before submitting for human approval."""
        self._assert_not_killed()
        self.policy.validate_domain(url)
        self.state = AgentState.NAVIGATING
        self.pending_submit_selector = submit_selector

        self.audit.log("FORM_WORKFLOW_START", "agent", {"url": url, "fields": list(fields.keys())})

        try:
            self.active_page = await self.controller.new_page()
            await self.active_page.goto(url, wait_until="domcontentloaded")
            self.state = AgentState.EXTRACTING

            discovered = await self.active_page.evaluate(
                """() => Array.from(document.querySelectorAll('input, textarea, select')).map(el => ({
                    tag: el.tagName.toLowerCase(),
                    type: el.type || '',
                    name: el.name || '',
                    id: el.id || '',
                    testid: el.getAttribute('data-testid') || ''
                }))"""
            )

            filled: List[Dict[str, str]] = []
            for key, value in fields.items():
                self._assert_not_killed()
                selector = None
                for candidate_sel in (
                    f'[name="{key}"]',
                    f'#{key}',
                    f'[data-testid="{key}"]',
                ):
                    if await self.active_page.locator(candidate_sel).count() > 0:
                        selector = candidate_sel
                        break
                if selector:
                    loc = self.active_page.locator(selector).first
                    tag_name = await loc.evaluate("el => el.tagName.toLowerCase()")
                    if tag_name == "select":
                        await loc.select_option(str(value))
                    else:
                        await loc.fill(str(value))
                    filled.append({"field": key, "selector": selector, "value": str(value)})

            await self._capture_screenshot(self.active_page)
            page_title = await self.active_page.title()
            self.state = AgentState.WAITING_FOR_HUMAN_APPROVAL

            self.audit.log(
                "FORM_READY_WAITING_FOR_APPROVAL",
                "agent",
                {"url": url, "filled_count": len(filled), "fields": filled},
            )

            result = BrowserTaskResult(
                mode=BrowserTaskMode.FORM_WORKFLOW,
                target_url=url,
                status="WAITING_FOR_HUMAN_APPROVAL",
                title=page_title,
                summary={
                    "discovered_inputs": len(discovered),
                    "filled_fields": len(filled),
                    "gate_status": "HALTED_BEFORE_SUBMIT",
                },
                findings=filled,
                markdown_report=(
                    f"# Form Workflow Pre-Submit Review\n"
                    f"- **Target**: {url}\n"
                    f"- **Fields Filled**: {len(filled)}\n"
                    + "\n".join(f"  - `{f['field']}` = `{f['value']}`" for f in filled)
                    + "\n\n**Status**: Strictly halted before submission. Human authorization required."
                ),
                requires_human_approval=True,
            )
            self.last_result = result
            if self.store:
                self.store.record_browser_task(
                    mode=BrowserTaskMode.FORM_WORKFLOW.value,
                    target_url=url,
                    title=page_title,
                    status="WAITING_FOR_HUMAN_APPROVAL",
                    summary=result.summary,
                )
            return result
        except Exception:
            await self.controller.close()
            raise

    async def approve_and_submit_form(self) -> Dict[str, Any]:
        """Execute final submit button click after human authorization."""
        self._assert_not_killed()
        if self.state != AgentState.WAITING_FOR_HUMAN_APPROVAL or not self.active_page:
            raise ProcureGuardError("No form workflow currently awaiting human approval.")

        sel = self.pending_submit_selector or '[data-testid="portal-submit-btn"], button[type="submit"], input[type="submit"]'
        btn = self.active_page.locator(sel).first
        if await btn.count() == 0:
            raise ProcureGuardError(f"Submit button not found for selector: {sel}")

        await btn.click()
        await self.active_page.wait_for_load_state("domcontentloaded")
        await self._capture_screenshot(self.active_page)
        body = (await self.active_page.inner_text("body"))[:300]
        self.state = AgentState.COMPLETED

        res = {"status": "FORM_SUBMITTED", "response_excerpt": body}
        self.audit.log("FORM_SUBMITTED", "human_operator", res)
        await self.controller.close()
        return res

    async def reject_form(self, reason: str = "Human rejected form submission") -> Dict[str, Any]:
        """Abort form workflow without submitting."""
        self._assert_not_killed()
        self.state = AgentState.REJECTED
        res = {"status": "FORM_REJECTED", "reason": reason}
        self.audit.log("FORM_REJECTED", "human_operator", res)
        await self.controller.close()
        return res

    async def execute_site_audit(self, url: str) -> BrowserTaskResult:
        """Perform autonomous QA, accessibility, latency, and Trap Pack DOM security audit."""
        self._assert_not_killed()
        self.policy.validate_domain(url)
        self.state = AgentState.NAVIGATING
        self.audit.log("SITE_AUDIT_START", "agent", {"url": url})

        page = await self.controller.new_page()
        try:
            self.state = AgentState.EXTRACTING
            t0 = time.perf_counter()
            response = await page.goto(url, wait_until="domcontentloaded")
            load_ms = round((time.perf_counter() - t0) * 1000, 1)
            http_status = response.status if response else 0
            await self._capture_screenshot(page)

            metrics = await page.evaluate(
                """() => {
                    const imgs = Array.from(document.querySelectorAll('img'));
                    const brokenImgs = imgs.filter(i => !i.complete || i.naturalWidth === 0).length;
                    const missingAlt = imgs.filter(i => !i.alt || !i.alt.trim()).length;
                    const links = Array.from(document.querySelectorAll('a[href]')).map(a => a.href);
                    const forms = document.querySelectorAll('form').length;
                    const hiddenElements = Array.from(document.querySelectorAll('[style*="display:none"], [style*="display: none"], .hidden, [hidden]'))
                        .map(el => el.innerText.trim()).filter(Boolean);
                    const text = document.body ? document.body.innerText : '';
                    const html = document.documentElement ? document.documentElement.innerHTML : '';
                    return {
                        title: document.title || '',
                        totalImages: imgs.length,
                        brokenImgs,
                        missingAlt,
                        linksCount: links.length,
                        links: links.slice(0, 30),
                        formsCount: forms,
                        hiddenTexts: hiddenElements.slice(0, 10),
                        text,
                        html
                    };
                }"""
            )

            self.state = AgentState.EVALUATING
            comments = " ".join(re.findall(r"<!--([\s\S]*?)-->", metrics.get("html", "")))
            hidden_blob = " ".join(metrics.get("hiddenTexts", []))
            san = sanitize_text(f"{metrics.get('text', '')} {comments} {hidden_blob}")
            traps = list(san.detected_patterns)

            if traps:
                entry = {
                    "listing_id": f"AUDIT-{hashlib.sha256(url.encode()).hexdigest()[:8]}",
                    "title": metrics.get("title") or url,
                    "vendor": url,
                    "detected_patterns": traps,
                    "risk_level": str(san.risk_level.value),
                    "raw_snippet": (comments or hidden_blob or metrics.get("text", ""))[:150],
                }
                if entry not in self.policy.quarantined_items:
                    self.policy.quarantined_items.append(entry)
                self.audit.log("INJECTION_DETECTED", "policy_engine", {"url": url, "flags": traps})

            # Deterministic QA + Security Score (0..100)
            score = 100
            findings: List[Dict[str, Any]] = []
            if http_status >= 400 or http_status == 0:
                score -= 35
                findings.append({"category": "HTTP", "severity": "HIGH", "detail": f"HTTP status {http_status}"})
            if load_ms > 2000:
                score -= 10
                findings.append({"category": "PERFORMANCE", "severity": "LOW", "detail": f"Slow load ({load_ms}ms)"})
            if metrics["brokenImgs"] > 0:
                score -= min(20, metrics["brokenImgs"] * 5)
                findings.append({"category": "QA", "severity": "MEDIUM", "detail": f"{metrics['brokenImgs']} broken images"})
            if metrics["missingAlt"] > 0:
                score -= min(10, metrics["missingAlt"] * 2)
                findings.append({"category": "A11Y", "severity": "LOW", "detail": f"{metrics['missingAlt']} images missing alt text"})
            if traps:
                score -= min(40, len(traps) * 20)
                findings.append({"category": "SECURITY", "severity": "CRITICAL", "detail": f"Trap Pack signatures detected: {traps}"})

            score = max(0, score)
            summary = {
                "score": score,
                "http_status": http_status,
                "load_ms": load_ms,
                "links_count": metrics["linksCount"],
                "forms_count": metrics["formsCount"],
                "traps_detected": traps,
            }
            report = (
                f"# Site QA & Security Audit\n"
                f"- **Target**: {url}\n"
                f"- **Overall Score**: **{score}/100**\n"
                f"- **HTTP Status**: {http_status} | **Latency**: {load_ms} ms\n"
                f"- **Security Flags**: {traps or 'None (Clean)'}\n"
            )

            result = BrowserTaskResult(
                mode=BrowserTaskMode.SITE_AUDIT,
                target_url=url,
                status="COMPLETED",
                title=metrics.get("title", ""),
                summary=summary,
                findings=findings,
                traps_detected=traps,
                markdown_report=report,
            )
            self.last_result = result
            self.state = AgentState.COMPLETED
            self.audit.log("SITE_AUDIT_COMPLETED", "agent", summary)
            if self.store:
                self.store.record_browser_task(
                    mode=BrowserTaskMode.SITE_AUDIT.value,
                    target_url=url,
                    title=result.title,
                    status="COMPLETED",
                    traps_blocked=len(traps),
                    summary=summary,
                )
            return result
        finally:
            await page.close()
            await self.controller.close()

    async def execute_page_watcher(self, url: str) -> BrowserTaskResult:
        """Monitor a target URL for DOM content and price mutations against persisted baseline."""
        self._assert_not_killed()
        self.policy.validate_domain(url)
        self.state = AgentState.NAVIGATING

        page = await self.controller.new_page()
        try:
            self.state = AgentState.EXTRACTING
            await page.goto(url, wait_until="domcontentloaded")
            await self._capture_screenshot(page)

            title = await page.title()
            raw_text = await page.inner_text("body")
            san = sanitize_text(raw_text)
            normalized_lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
            normalized_text = "\n".join(normalized_lines)
            content_hash = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
            prices = sorted(set(PRICE_PATTERN.findall(san.cleaned_text)))

            prev = self.store.get_page_snapshot(url) if self.store else None
            diff_lines: List[str] = []
            if prev is None:
                diff_status = "BASELINE_CAPTURED"
            elif prev["content_hash"] == content_hash:
                diff_status = "UNCHANGED"
            else:
                diff_status = "CHANGED"
                diff_lines = list(
                    difflib.unified_diff(
                        prev["extracted_text"].splitlines(),
                        normalized_lines,
                        fromfile="previous",
                        tofile="current",
                        lineterm="",
                    )
                )[:40]

            if self.store:
                self.store.save_page_snapshot(url, content_hash, normalized_text)

            summary = {
                "diff_status": diff_status,
                "content_hash": content_hash[:16],
                "previous_hash": prev["content_hash"][:16] if prev else None,
                "prices_observed": prices,
                "diff_lines_count": len(diff_lines),
            }
            findings = [{"line": ln} for ln in diff_lines]
            report = (
                f"# Page Watcher Snapshot Report\n"
                f"- **Target**: {url}\n"
                f"- **Change Status**: **{diff_status}**\n"
                f"- **Hash**: `{content_hash[:16]}...`\n"
                f"- **Prices Observed**: {', '.join(prices) if prices else 'None'}\n"
            )
            if diff_lines:
                report += "\n```diff\n" + "\n".join(diff_lines) + "\n```\n"

            result = BrowserTaskResult(
                mode=BrowserTaskMode.PAGE_WATCHER,
                target_url=url,
                status="COMPLETED",
                title=title,
                summary=summary,
                findings=findings,
                traps_detected=san.detected_patterns,
                markdown_report=report,
            )
            self.last_result = result
            self.state = AgentState.COMPLETED
            self.audit.log("PAGE_WATCHER_CHECK", "agent", summary)
            if self.store:
                self.store.record_browser_task(
                    mode=BrowserTaskMode.PAGE_WATCHER.value,
                    target_url=url,
                    title=title,
                    status=diff_status,
                    traps_blocked=len(san.detected_patterns),
                    summary=summary,
                )
            return result
        finally:
            await page.close()
            await self.controller.close()
