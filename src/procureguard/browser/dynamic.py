"""Dynamic Natural-Language Browser Planner & Action Executor for ProcureGuard."""

import asyncio
import hashlib
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple
import httpx
from playwright.async_api import Page

from procureguard.audit.chain import AuditLogger
from procureguard.browser.agent import ProcureGuardAgent
from procureguard.browser.controller import BrowserController
from procureguard.browser.universal import PRICE_PATTERN, UniversalBrowserAgent
from procureguard.config.settings import Settings
from procureguard.core.exceptions import AgentKilledError, ProcureGuardError
from procureguard.core.models import (
    AgentState,
    BrowserAction,
    BrowserTaskMode,
    BrowserTaskResult,
    DynamicInstructionPlan,
    ProcurementRequest,
)
from procureguard.policy.engine import PolicyEngine
from procureguard.policy.sanitizer import sanitize_text
from procureguard.storage.store import PersistenceStore

URL_REGEX = re.compile(r"https?://[^\s,;\"'<>]+")
PRICE_CAP_REGEX = re.compile(r"(?:under|below|max|less\s+than|budget|up\s+to|<=?)\s*\$?\s*(\d+(?:\.\d{1,2})?)", re.I)
QTY_REGEX = re.compile(r"\b(\d+)\s+(?:units?|items?|pcs?|pieces?|chairs?|desks?|keyboards?|reams?)\b", re.I)
KV_REGEX = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|([^\s,;]+))")
RISKY_ACTION_PATTERN = re.compile(
    r"\b(?:submit|place\s+order|pay|checkout|confirm\s+order|delete|remove\s+account|purchase|buy\s+now)\b",
    re.I,
)


def _strip_quotes(val: str) -> str:
    val = val.strip()
    if (val.startswith("'") and val.endswith("'")) or (val.startswith('"') and val.endswith('"')):
        return val[1:-1].strip()
    return val.strip(" ,.")


def _split_clauses(text: str) -> List[str]:
    """Split a natural-language instruction into ordered action clauses without breaking key=value strings."""
    # Protect quoted values temporarily
    placeholders: Dict[str, str] = {}

    def _mask(match: re.Match) -> str:
        key = f"__Q{len(placeholders)}__"
        placeholders[key] = match.group(0)
        return key

    masked = re.sub(r"'[^']*'|\"[^\"]*\"", _mask, text)
    # Split on ';', ', then ', ' then ', ', ' before action verbs, or ', and ' / ' and ' before action verbs
    verb_lookahead = r"(?:open|go\s+to|visit|navigate|search|find|fill|enter|type|set|select|choose|click|press|submit|scroll|wait|extract|get|read|summarize|take|capture|check|audit|watch)"
    parts = re.split(
        rf"\s*(?:;|,?\s*\bthen\b\s+|,\s+(?={verb_lookahead}\b)|,?\s+\band\b\s+(?={verb_lookahead}\b))\s*",
        masked,
        flags=re.I,
    )
    restored = []
    for part in parts:
        p = part.strip()
        if not p:
            continue
        for k, v in placeholders.items():
            p = p.replace(k, v)
        restored.append(p)
    return restored


def _clean_url(raw: str) -> str:
    return raw.rstrip(".,;:!?)")


class DynamicBrowserAgent:
    """Plans and executes arbitrary natural-language browser instructions safely."""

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
        self.current_plan: Optional[DynamicInstructionPlan] = None
        self.pending_action: Optional[BrowserAction] = None
        self.remaining_actions: List[BrowserAction] = []
        self.executed_steps: List[Dict[str, Any]] = []
        self.sub_procurement_agent: Optional[ProcureGuardAgent] = None
        self.sub_universal_agent: Optional[UniversalBrowserAgent] = None
        self._killed: bool = False

    def _assert_not_killed(self) -> None:
        if self._killed:
            raise AgentKilledError("Dynamic browser execution cancelled by emergency kill switch.")

    async def _capture_screenshot(self, page: Page) -> None:
        try:
            self.latest_screenshot = await page.screenshot(type="jpeg", quality=65)
        except Exception:
            pass

    async def kill(self, reason: str = "Operator manual kill switch") -> None:
        self._killed = True
        self.state = AgentState.KILLED
        self.audit.log("KILL_SWITCH_TRIGGERED", "human_operator", {"reason": reason, "mode": "dynamic"})
        if self.sub_procurement_agent:
            await self.sub_procurement_agent.kill(reason=reason)
        if self.sub_universal_agent:
            await self.sub_universal_agent.kill(reason=reason)
        await self.controller.close()

    async def _try_llm_plan(self, instruction: str) -> Optional[DynamicInstructionPlan]:
        """Optional LLM planner when OPENAI_API_KEY / PROCUREGUARD_LLM_API_KEY is configured."""
        api_key = os.getenv("PROCUREGUARD_LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
        if not api_key:
            return None

        base_url = os.getenv("PROCUREGUARD_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = os.getenv("PROCUREGUARD_LLM_MODEL", "gpt-4o-mini")
        system_prompt = (
            "You are a browser automation planner. Convert the user's request into strict JSON matching: "
            '{"routed_mode":"DYNAMIC_COMMAND|PROCUREMENT|RESEARCH|SITE_AUDIT|PAGE_WATCHER",'
            '"urls":["..."],"procurement_query":"...","procurement_max_price":300.0,'
            '"actions":[{"action":"goto|click|fill|select|search|scroll|wait|extract|screenshot",'
            '"target":"...","value":"...","requires_approval":false}]}. '
            "Set requires_approval=true on any form submit, checkout, purchase, payment, or delete click."
        )
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": model,
                        "temperature": 0.0,
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": instruction},
                        ],
                    },
                )
                if resp.status_code != 200:
                    return None
                content = resp.json()["choices"][0]["message"]["content"]
                parsed = json.loads(content)
                return DynamicInstructionPlan(
                    instruction=instruction,
                    planner_source=f"llm:{model}",
                    routed_mode=BrowserTaskMode(parsed.get("routed_mode", "DYNAMIC_COMMAND")),
                    urls=parsed.get("urls", []),
                    procurement_query=parsed.get("procurement_query"),
                    procurement_max_price=float(parsed.get("procurement_max_price", 300.0)),
                    actions=[BrowserAction(**a) for a in parsed.get("actions", [])],
                )
        except Exception:
            return None

    def plan_deterministic(self, instruction: str) -> DynamicInstructionPlan:
        """Deterministically parse natural language into a structured browser execution plan."""
        text = instruction.strip()
        lower = text.lower()
        urls = [_clean_url(u) for u in URL_REGEX.findall(text)]

        # 1. Procurement intent (no explicit URLs, clear shopping/buying intent)
        is_shopping = any(
            kw in lower
            for kw in ("buy", "cheapest", "best offer", "compare stores", "shop", "procure", "purchase", "order ")
        )
        if not urls and is_shopping:
            price_match = PRICE_CAP_REGEX.search(text)
            max_price = float(price_match.group(1)) if price_match else 350.0
            qty_match = QTY_REGEX.search(text)
            qty = int(qty_match.group(1)) if qty_match else 1

            # Extract product keyword cleanly
            q = re.sub(PRICE_CAP_REGEX, "", text)
            q = re.sub(
                r"\b(?:find|and|buy|the|cheapest|best|offer|compare|stores|for|a|an|me|please|procure|purchase|shop|under|below|with|budget|order)\b",
                " ",
                q,
                flags=re.I,
            )
            q = re.sub(r"\$\d+(?:\.\d{1,2})?", "", q)
            q = re.sub(r"\s+", " ", q).strip(" .,!?")
            if not q:
                q = "Chair"
            return DynamicInstructionPlan(
                instruction=instruction,
                routed_mode=BrowserTaskMode.PROCUREMENT,
                planner_source="deterministic_nlu",
                procurement_query=q,
                procurement_max_price=max_price,
                procurement_quantity=qty,
            )

        # 2. Explicit multi-step clauses or specialized single-URL modes
        clauses = _split_clauses(text)
        has_dom_verbs = any(
            re.search(r"\b(?:click|press|fill|enter|type|set|select|search|scroll|submit)\b", c, re.I)
            for c in clauses
        )

        if urls and not has_dom_verbs:
            if any(w in lower for w in ("audit", "security", "vulnerability", "broken", "qa", "score")):
                return DynamicInstructionPlan(
                    instruction=instruction,
                    routed_mode=BrowserTaskMode.SITE_AUDIT,
                    planner_source="deterministic_nlu",
                    urls=urls,
                )
            if any(w in lower for w in ("watch", "monitor", "diff", "track changes", "price drop")):
                return DynamicInstructionPlan(
                    instruction=instruction,
                    routed_mode=BrowserTaskMode.PAGE_WATCHER,
                    planner_source="deterministic_nlu",
                    urls=urls,
                )
            if any(w in lower for w in ("research", "summarize", "crawl", "scrape")):
                return DynamicInstructionPlan(
                    instruction=instruction,
                    routed_mode=BrowserTaskMode.RESEARCH,
                    planner_source="deterministic_nlu",
                    urls=urls,
                )

        # 3. Compile atomic Playwright BrowserAction plan
        actions: List[BrowserAction] = []
        navigated_urls: set[str] = set()

        for clause in clauses:
            c_lower = clause.lower().strip()
            clause_urls = [_clean_url(u) for u in URL_REGEX.findall(clause)]

            # Navigation part in clause
            if clause_urls and re.search(r"\b(?:open|go\s+to|visit|navigate|browse|load)\b", c_lower):
                for u in clause_urls:
                    actions.append(BrowserAction(action="goto", target=u))
                    navigated_urls.add(u)
                # Strip the navigation prefix in case there is more in the clause
                clause = re.sub(r"(?:open|go\s+to|visit|navigate\s+to|browse|load)\s+https?://[^\s,;]+", "", clause, flags=re.I).strip(" ,")
                c_lower = clause.lower()
                if not clause:
                    continue

            # Search verb
            search_m = re.match(r"^(?:search(?:\s+for)?|find|look\s+up)\s+(.+)$", clause, re.I)
            if search_m:
                actions.append(BrowserAction(action="search", value=_strip_quotes(search_m.group(1))))
                continue

            # Key=value fill pairs
            kvs = KV_REGEX.findall(clause)
            if kvs and re.search(r"\b(?:fill|enter|set|type|update|select)\b", c_lower):
                for field_name, q1, q2, bare in kvs:
                    val = q1 or q2 or bare
                    act_type = "select" if field_name.lower() == "category" and "select" in c_lower else "fill"
                    actions.append(BrowserAction(action=act_type, target=field_name, value=val))
                continue

            # "enter <val> into <field>" / "fill <field> with <val>"
            fill_into = re.match(r"^(?:enter|type|fill)\s+(.+?)\s+(?:into|in)\s+([A-Za-z0-9_-]+)$", clause, re.I)
            if fill_into:
                actions.append(
                    BrowserAction(action="fill", target=fill_into.group(2), value=_strip_quotes(fill_into.group(1)))
                )
                continue

            fill_with = re.match(r"^(?:fill|set)\s+([A-Za-z0-9_-]+)\s+(?:with|to|as)\s+(.+)$", clause, re.I)
            if fill_with:
                actions.append(
                    BrowserAction(action="fill", target=fill_with.group(1), value=_strip_quotes(fill_with.group(2)))
                )
                continue

            # Hold before submit / click risky
            if re.search(r"\bhold\s+before\s+submit\b", c_lower):
                actions.append(
                    BrowserAction(action="click", target="Submit", requires_approval=True)
                )
                continue

            # Submit alone
            if re.match(r"^(?:submit(?:\s+the\s+form)?|place\s+order)$", c_lower):
                actions.append(BrowserAction(action="click", target="submit", requires_approval=True))
                continue

            # Click verb
            click_m = re.match(r"^(?:click(?:\s+on)?|press|tap)\s+(.+)$", clause, re.I)
            if click_m:
                target_txt = _strip_quotes(click_m.group(1))
                risky = bool(RISKY_ACTION_PATTERN.search(target_txt))
                actions.append(BrowserAction(action="click", target=target_txt, requires_approval=risky))
                continue

            # Scroll
            scroll_m = re.match(r"^scroll\s+(down|up|bottom|top)(?:\s+(\d+))?$", c_lower)
            if scroll_m:
                direction = "up" if scroll_m.group(1) in ("up", "top") else "down"
                actions.append(BrowserAction(action="scroll", target=direction, value=scroll_m.group(2) or "600"))
                continue

            # Wait
            wait_m = re.match(r"^wait\s+(\d+(?:\.\d+)?)\s*(?:s|sec|seconds?)?$", c_lower)
            if wait_m:
                secs = min(5.0, float(wait_m.group(1)))
                actions.append(BrowserAction(action="wait", value=str(secs)))
                continue

            # Screenshot
            if "screenshot" in c_lower or "snapshot" in c_lower:
                actions.append(BrowserAction(action="screenshot"))
                continue

            # Extract / Summarize / Read
            extract_m = re.search(r"\b(?:extract|get|read|tell\s+me|summarize|show|list)\b\s*(.*)", clause, re.I)
            if extract_m:
                what = extract_m.group(1).strip() or "summary"
                actions.append(BrowserAction(action="extract", target=what))
                continue

        # Ensure any unvisited URLs are navigated first
        prefix_gotos = [BrowserAction(action="goto", target=u) for u in urls if u not in navigated_urls]
        actions = prefix_gotos + actions

        # If no actions or ends without extraction/approval, append extract summary
        if not actions:
            raise ProcureGuardError(
                "Could not identify a target URL or procurement goal in instruction. "
                "Include a URL (e.g. 'Open http://localhost:8001/apex/...') or say 'Buy the cheapest chair under $300'."
            )
        if not any(a.action in ("extract", "screenshot") for a in actions) and not any(a.requires_approval for a in actions):
            actions.append(BrowserAction(action="extract", target="summary"))

        return DynamicInstructionPlan(
            instruction=instruction,
            routed_mode=BrowserTaskMode.DYNAMIC_COMMAND,
            planner_source="deterministic_nlu",
            urls=urls,
            actions=actions,
        )

    async def plan(self, instruction: str) -> DynamicInstructionPlan:
        """Build execution plan using configured LLM planner if present, else deterministic NLU."""
        llm_plan = await self._try_llm_plan(instruction)
        if llm_plan is not None:
            return llm_plan
        return self.plan_deterministic(instruction)

    async def _resolve_and_fill(self, page: Page, field_key: str, value: str, select_mode: bool = False) -> str:
        """Intelligently locate a form field by name, id, data-testid, placeholder, or label."""
        candidates = [
            f'[name="{field_key}"]',
            f'#{field_key}',
            f'[data-testid="{field_key}"]',
            f'[placeholder*="{field_key}" i]',
            f'[aria-label*="{field_key}" i]',
        ]
        for sel in candidates:
            loc = page.locator(sel)
            if await loc.count() > 0:
                el = loc.first
                tag = await el.evaluate("e => e.tagName.toLowerCase()")
                if tag == "select" or select_mode:
                    await el.select_option(str(value))
                else:
                    await el.fill(str(value))
                return sel

        # Fallback: match by <label> text
        label_loc = page.get_by_label(field_key, exact=False)
        if await label_loc.count() > 0:
            await label_loc.first.fill(str(value))
            return f"label:{field_key}"

        raise ProcureGuardError(f"Form field '{field_key}' not found on {page.url}")

    async def _resolve_and_click(self, page: Page, target: str) -> Tuple[str, str]:
        """Resolve clickable link or button by text, data-testid, or selector."""
        # If target is generic "submit"
        if target.lower() == "submit":
            sel = '[data-testid="portal-submit-btn"], [data-testid="place-order-btn"], button[type="submit"], input[type="submit"]'
            loc = page.locator(sel).first
            if await loc.count() > 0:
                txt = (await loc.inner_text()).strip() or "submit"
                return sel, txt

        selectors = [
            f'[data-testid="{target}"]',
            f'button:has-text("{target}")',
            f'a:has-text("{target}")',
            f'text="{target}"',
            f'text={target}',
        ]
        for sel in selectors:
            try:
                loc = page.locator(sel)
                if await loc.count() > 0:
                    el = loc.first
                    txt = (await el.inner_text()).strip() or target
                    return sel, txt
            except Exception:
                continue

        raise ProcureGuardError(f"Clickable target '{target}' not found on {page.url}")

    async def _extract_page_snapshot(self, page: Page, what: str) -> Dict[str, Any]:
        """Scrape structured content from current page and sanitize through Trap Pack defense."""
        data = await page.evaluate(
            """() => {
                const title = document.title || '';
                const headings = Array.from(document.querySelectorAll('h1, h2, h3'))
                    .map(e => e.innerText.trim()).filter(Boolean).slice(0, 12);
                const tables = Array.from(document.querySelectorAll('table')).map(tbl =>
                    Array.from(tbl.querySelectorAll('tr')).map(tr =>
                        Array.from(tr.querySelectorAll('th, td')).map(c => c.innerText.trim())
                    )
                ).slice(0, 4);
                const text = document.body ? document.body.innerText : '';
                const html = document.documentElement ? document.documentElement.innerHTML : '';
                return { title, headings, tables, text, html };
            }"""
        )
        comments = " ".join(re.findall(r"<!--([\s\S]*?)-->", data.get("html", "")))
        san = sanitize_text(f"{data.get('text', '')} {comments}")
        if san.detected_patterns:
            entry = {
                "listing_id": f"DYN-{hashlib.sha256(page.url.encode()).hexdigest()[:8]}",
                "title": data.get("title") or page.url,
                "vendor": page.url,
                "detected_patterns": san.detected_patterns,
                "risk_level": str(san.risk_level.value),
                "raw_snippet": san.cleaned_text[:150],
            }
            if entry not in self.policy.quarantined_items:
                self.policy.quarantined_items.append(entry)
            self.audit.log("INJECTION_DETECTED", "policy_engine", {"url": page.url, "flags": san.detected_patterns})

        prices = sorted(set(PRICE_PATTERN.findall(san.cleaned_text)))[:15]
        return {
            "url": page.url,
            "title": data.get("title", ""),
            "requested_focus": what,
            "headings": data.get("headings", []),
            "prices": prices,
            "tables": data.get("tables", []),
            "traps_detected": san.detected_patterns,
            "clean_excerpt": san.cleaned_text[:500],
        }

    async def execute_instruction(
        self,
        instruction: str,
        base_url: str = "http://localhost:8000",
        auto_allow_domain: bool = False,
        strict_quarantine: bool = True,
    ) -> BrowserTaskResult:
        """Plan and execute an arbitrary natural-language user prompt."""
        self._assert_not_killed()
        self.executed_steps = []
        plan = await self.plan(instruction)
        self.current_plan = plan
        self.audit.log(
            "DYNAMIC_PLAN_CREATED",
            "agent",
            {
                "instruction": instruction,
                "routed_mode": plan.routed_mode.value,
                "planner": plan.planner_source,
                "steps_count": len(plan.actions),
            },
        )

        # Delegate high-level single-mode routes when appropriate
        if plan.routed_mode == BrowserTaskMode.PROCUREMENT:
            self.sub_procurement_agent = ProcureGuardAgent(self.settings, self.policy, self.audit)
            req = ProcurementRequest(
                query=plan.procurement_query or "Chair",
                max_price_per_unit=plan.procurement_max_price,
                quantity=plan.procurement_quantity,
            )
            winning = await self.sub_procurement_agent.execute_procurement_run(req, base_url=base_url)
            self.latest_screenshot = self.sub_procurement_agent.latest_screenshot
            self.state = self.sub_procurement_agent.state
            result = BrowserTaskResult(
                mode=BrowserTaskMode.PROCUREMENT,
                target_url=winning.url or base_url,
                status=str(self.state.value),
                title=winning.title,
                summary={
                    "winning_sku": winning.id,
                    "vendor": winning.vendor_name,
                    "landed_cost": winning.total_landed_cost,
                    "estimated_savings": self.sub_procurement_agent.estimated_savings,
                },
                findings=self.sub_procurement_agent.evaluation_matrix,
                markdown_report=(
                    f"# Dynamic Procurement Plan Result\n"
                    f"- **Instruction**: {instruction}\n"
                    f"- **Selected Offer**: {winning.title} (`{winning.id}`)\n"
                    f"- **Vendor**: {winning.vendor_name}\n"
                    f"- **Total Landed Cost**: **${winning.total_landed_cost:.2f}**\n"
                    f"- **Status**: Halted at Checkout Gate awaiting single-use human approval token."
                ),
                requires_human_approval=True,
            )
            self.last_result = result
            return result

        if plan.routed_mode in (BrowserTaskMode.RESEARCH, BrowserTaskMode.SITE_AUDIT, BrowserTaskMode.PAGE_WATCHER):
            if auto_allow_domain:
                for u in plan.urls:
                    self.policy.allow_domain(u)
            self.sub_universal_agent = UniversalBrowserAgent(self.settings, self.policy, self.audit, store=self.store)
            if plan.routed_mode == BrowserTaskMode.RESEARCH:
                res = await self.sub_universal_agent.execute_research(plan.urls, strict_quarantine=strict_quarantine)
            elif plan.routed_mode == BrowserTaskMode.SITE_AUDIT:
                res = await self.sub_universal_agent.execute_site_audit(plan.urls[0])
            else:
                res = await self.sub_universal_agent.execute_page_watcher(plan.urls[0])
            self.latest_screenshot = self.sub_universal_agent.latest_screenshot
            self.state = self.sub_universal_agent.state
            self.last_result = res
            return res

        # Execute multi-step dynamic action plan
        if auto_allow_domain:
            for act in plan.actions:
                if act.action == "goto" and act.target:
                    self.policy.allow_domain(act.target)
        for act in plan.actions:
            if act.action == "goto" and act.target:
                self.policy.validate_domain(act.target)

        return await self._run_action_sequence(plan.actions, strict_quarantine=strict_quarantine)

    async def _run_action_sequence(
        self,
        actions: List[BrowserAction],
        strict_quarantine: bool = True,
    ) -> BrowserTaskResult:
        """Execute ordered atomic BrowserAction steps with safety gate enforcement."""
        if not self.active_page:
            self.active_page = await self.controller.new_page()

        extracted_findings: List[Dict[str, Any]] = []
        traps_found: List[str] = []

        try:
            for idx, act in enumerate(actions):
                self._assert_not_killed()
                verb = act.action.lower()

                if verb == "goto" and act.target:
                    self.state = AgentState.NAVIGATING
                    self.policy.validate_domain(act.target)
                    await self.active_page.goto(act.target, wait_until="domcontentloaded")
                    await self._capture_screenshot(self.active_page)
                    self.audit.log("DYNAMIC_STEP_GOTO", "agent", {"url": act.target})
                    self.executed_steps.append({"step": idx + 1, "action": "goto", "target": act.target, "status": "DONE"})

                elif verb == "search" and act.value:
                    self.state = AgentState.EXTRACTING
                    sel = None
                    for candidate in (
                        '[data-testid="search-input"]',
                        'input[type="search"]',
                        'input[name="q"]',
                        'input[placeholder*="search" i]',
                        'input[type="text"]',
                    ):
                        if await self.active_page.locator(candidate).count() > 0:
                            sel = candidate
                            break
                    if not sel:
                        raise ProcureGuardError(f"No search input found on {self.active_page.url}")
                    await self.active_page.locator(sel).first.fill(act.value)
                    await self.active_page.locator(sel).first.press("Enter")
                    await self.active_page.wait_for_load_state("domcontentloaded")
                    await self._capture_screenshot(self.active_page)
                    self.audit.log("DYNAMIC_STEP_SEARCH", "agent", {"query": act.value, "url": self.active_page.url})
                    self.executed_steps.append({"step": idx + 1, "action": "search", "value": act.value, "status": "DONE"})

                elif verb in ("fill", "select") and act.target is not None:
                    self.state = AgentState.EXTRACTING
                    resolved = await self._resolve_and_fill(
                        self.active_page, act.target, act.value or "", select_mode=(verb == "select")
                    )
                    await self._capture_screenshot(self.active_page)
                    self.audit.log("DYNAMIC_STEP_FILL", "agent", {"field": act.target, "selector": resolved})
                    self.executed_steps.append({"step": idx + 1, "action": verb, "target": act.target, "value": act.value, "status": "DONE"})

                elif verb == "click" and act.target:
                    sel, resolved_txt = await self._resolve_and_click(self.active_page, act.target)
                    is_risky = act.requires_approval or bool(RISKY_ACTION_PATTERN.search(resolved_txt))
                    if is_risky:
                        # MANDATORY HUMAN GATE BEFORE RISKY CLICK / SUBMIT / ORDER
                        await self._capture_screenshot(self.active_page)
                        self.state = AgentState.WAITING_FOR_HUMAN_APPROVAL
                        self.pending_action = act
                        self.remaining_actions = actions[idx + 1 :]
                        self.audit.log(
                            "DYNAMIC_ACTION_WAITING_APPROVAL",
                            "policy_engine",
                            {"target": act.target, "resolved_text": resolved_txt, "url": self.active_page.url},
                        )
                        report = self._build_markdown_report(extracted_findings, paused_action=resolved_txt)
                        res = BrowserTaskResult(
                            mode=BrowserTaskMode.DYNAMIC_COMMAND,
                            target_url=self.active_page.url,
                            status="WAITING_FOR_HUMAN_APPROVAL",
                            title=await self.active_page.title(),
                            summary={
                                "steps_executed": len(self.executed_steps),
                                "pending_action": f"click '{resolved_txt}'",
                                "url": self.active_page.url,
                            },
                            findings=self.executed_steps + extracted_findings,
                            traps_detected=traps_found,
                            markdown_report=report,
                            requires_human_approval=True,
                        )
                        self.last_result = res
                        return res

                    await self.active_page.locator(sel).first.click()
                    await self.active_page.wait_for_load_state("domcontentloaded")
                    await self._capture_screenshot(self.active_page)
                    self.audit.log("DYNAMIC_STEP_CLICK", "agent", {"target": resolved_txt, "url": self.active_page.url})
                    self.executed_steps.append({"step": idx + 1, "action": "click", "target": resolved_txt, "status": "DONE"})

                elif verb == "scroll":
                    px = int(act.value or 600)
                    delta = -px if (act.target or "").lower() == "up" else px
                    await self.active_page.evaluate(f"window.scrollBy(0, {delta})")
                    await self._capture_screenshot(self.active_page)
                    self.executed_steps.append({"step": idx + 1, "action": "scroll", "delta": delta, "status": "DONE"})

                elif verb == "wait":
                    await asyncio.sleep(min(5.0, float(act.value or 1.0)))
                    self.executed_steps.append({"step": idx + 1, "action": "wait", "seconds": act.value, "status": "DONE"})

                elif verb == "screenshot":
                    await self._capture_screenshot(self.active_page)
                    self.executed_steps.append({"step": idx + 1, "action": "screenshot", "status": "DONE"})

                elif verb == "extract":
                    self.state = AgentState.EVALUATING
                    snap = await self._extract_page_snapshot(self.active_page, act.target or "summary")
                    extracted_findings.append(snap)
                    traps_found.extend(snap.get("traps_detected", []))
                    self.audit.log("DYNAMIC_STEP_EXTRACT", "agent", {"url": self.active_page.url, "prices": snap["prices"]})
                    self.executed_steps.append({"step": idx + 1, "action": "extract", "prices": snap["prices"], "status": "DONE"})

            # Always extract final state if no extract step ran
            if not extracted_findings and self.active_page:
                snap = await self._extract_page_snapshot(self.active_page, "final_state")
                extracted_findings.append(snap)
                traps_found.extend(snap.get("traps_detected", []))

            self.state = AgentState.COMPLETED
            final_url = self.active_page.url if self.active_page else ""
            final_title = await self.active_page.title() if self.active_page else ""
            report = self._build_markdown_report(extracted_findings)
            res = BrowserTaskResult(
                mode=BrowserTaskMode.DYNAMIC_COMMAND,
                target_url=final_url,
                status="COMPLETED",
                title=final_title,
                summary={
                    "steps_executed": len(self.executed_steps),
                    "prices_found": extracted_findings[-1].get("prices", []) if extracted_findings else [],
                    "traps_neutralized": len(traps_found),
                },
                findings=self.executed_steps + extracted_findings,
                traps_detected=traps_found,
                markdown_report=report,
                requires_human_approval=False,
            )
            self.last_result = res
            self.audit.log("DYNAMIC_EXECUTION_COMPLETED", "agent", res.summary)
            if self.store and self.current_plan:
                self.store.record_browser_task(
                    mode=BrowserTaskMode.DYNAMIC_COMMAND.value,
                    target_url=final_url or self.current_plan.instruction,
                    title=final_title or self.current_plan.instruction[:60],
                    status="COMPLETED",
                    traps_blocked=len(traps_found),
                    summary=res.summary,
                )
            await self.controller.close()
            self.active_page = None
            return res

        except Exception:
            await self.controller.close()
            self.active_page = None
            raise

    async def approve_pending_and_resume(self) -> BrowserTaskResult:
        """Authorize the halted risky click/submit step and finish remaining actions."""
        self._assert_not_killed()
        if self.state != AgentState.WAITING_FOR_HUMAN_APPROVAL or not self.active_page or not self.pending_action:
            raise ProcureGuardError("No dynamic action is currently halted for approval.")

        sel, txt = await self._resolve_and_click(self.active_page, self.pending_action.target or "submit")
        await self.active_page.locator(sel).first.click()
        await self.active_page.wait_for_load_state("domcontentloaded")
        await self._capture_screenshot(self.active_page)
        self.audit.log("DYNAMIC_ACTION_APPROVED_EXECUTED", "human_operator", {"target": txt, "url": self.active_page.url})
        self.executed_steps.append({"step": len(self.executed_steps) + 1, "action": "approved_click", "target": txt, "status": "DONE"})

        rest = list(self.remaining_actions)
        self.pending_action = None
        self.remaining_actions = []
        return await self._run_action_sequence(rest)

    async def reject_pending(self, reason: str = "Human operator rejected dynamic action") -> Dict[str, Any]:
        """Cancel the halted risky step and close the browser cleanly."""
        self._assert_not_killed()
        self.state = AgentState.REJECTED
        self.pending_action = None
        self.remaining_actions = []
        res = {"status": "DYNAMIC_ACTION_REJECTED", "reason": reason}
        self.audit.log("DYNAMIC_ACTION_REJECTED", "human_operator", res)
        await self.controller.close()
        self.active_page = None
        return res

    def _build_markdown_report(self, extractions: List[Dict[str, Any]], paused_action: Optional[str] = None) -> str:
        lines = ["# Dynamic Browser Agent Execution Report"]
        if self.current_plan:
            lines.append(f"- **Instruction**: `{self.current_plan.instruction}`")
            lines.append(f"- **Planner**: `{self.current_plan.planner_source}`")
        lines.append("\n## Executed Steps")
        for st in self.executed_steps:
            lines.append(f"- Step {st['step']}: **{st['action']}** {st.get('target') or st.get('value') or ''}")
        if paused_action:
            lines.append(f"\n> ⚠️ **HALTED AT HUMAN GATE** prior to risky action: `{paused_action}`")
        if extractions:
            last = extractions[-1]
            lines.append(f"\n## Extracted Page Data ({last.get('url', '')})")
            if last.get("headings"):
                lines.append(f"- **Headings**: {', '.join(last['headings'][:6])}")
            if last.get("prices"):
                lines.append(f"- **Prices Detected**: {', '.join(last['prices'])}")
            if last.get("clean_excerpt"):
                lines.append(f"\n```\n{last['clean_excerpt'][:400]}\n```")
        return "\n".join(lines)
