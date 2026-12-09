"""Dynamic Natural-Language Browser Planner, Live DOM Observer, and Resilient Executor."""

import asyncio
from datetime import date, timedelta
from difflib import SequenceMatcher
import hashlib
import json
import os
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, TypeVar
from urllib.parse import quote_plus
import httpx
from playwright.async_api import Page

from procureguard.audit.chain import AuditLogger
from procureguard.browser.agent import ProcureGuardAgent
from procureguard.browser.controller import BrowserController
from procureguard.browser.universal import PRICE_PATTERN, UniversalBrowserAgent
from procureguard.config.settings import Settings
from procureguard.core.exceptions import AgentKilledError, PolicyViolationError, ProcureGuardError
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

T = TypeVar("T")

URL_REGEX = re.compile(r"https?://[^\s,;\"'<>]+")
BARE_DOMAIN_REGEX = re.compile(
    r"\b((?:[a-z0-9-]+\.)+(?:com|org|net|io|ai|dev|edu|gov|co|local)(?:/[^\s,;\"'<>]*)?)\b",
    re.I,
)
PRICE_CAP_REGEX = re.compile(r"(?:under|below|max|less\s+than|budget|up\s+to|<=?)\s*\$?\s*(\d+(?:\.\d{1,2})?)", re.I)
QTY_REGEX = re.compile(r"\b(\d+)\s+(?:units?|items?|pcs?|pieces?|chairs?|desks?|keyboards?|reams?)\b", re.I)
KV_REGEX = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|([^\s,;]+))")
LOGIN_REGEX = re.compile(
    r"\b(?:log\s*in|sign\s*in)\s+(?:as|with)?\s*(?:user(?:name)?\s*=?\s*)?([A-Za-z0-9_.@-]+)\s*(?:/|and\s+(?:password\s*=?\s*)?|with\s+(?:password\s*=?\s*)?|password\s*=?\s*)\s*([^\s,;]+)",
    re.I,
)
RISKY_ACTION_PATTERN = re.compile(
    r"\b(?:submit|place\s+order|pay|checkout|confirm\s+order|confirm\s+booking|book\s+ticket|authorize|delete|remove\s+account|purchase|buy\s+now)\b",
    re.I,
)


def _strip_quotes(val: str) -> str:
    val = val.strip()
    if (val.startswith("'") and val.endswith("'")) or (val.startswith('"') and val.endswith('"')):
        return val[1:-1].strip()
    return val.strip(" ,.")


def _clean_url(raw: str) -> str:
    return raw.rstrip(".,;:!?)")


def _similarity(a: str, b: str) -> float:
    al, bl = a.strip().lower(), b.strip().lower()
    if not al or not bl:
        return 0.0
    if al == bl:
        return 1.0
    if al in bl or bl in al:
        return 0.88
    tokens_a = set(re.findall(r"[a-z0-9]+", al))
    tokens_b = set(re.findall(r"[a-z0-9]+", bl))
    token_overlap = (len(tokens_a & tokens_b) / len(tokens_a)) if tokens_a else 0.0
    seq = SequenceMatcher(None, al, bl).ratio()
    return max(seq, token_overlap * 0.85)


def _split_clauses(text: str) -> List[str]:
    """Split a natural-language instruction into ordered action clauses without breaking key=value strings."""
    placeholders: Dict[str, str] = {}

    def _mask(match: re.Match) -> str:
        key = f"__Q{len(placeholders)}__"
        placeholders[key] = match.group(0)
        return key

    masked = re.sub(r"'[^']*'|\"[^\"]*\"", _mask, text)
    verb_lookahead = (
        r"(?:open|go\s+to|visit|navigate|browse|load|search|find|fill|enter|type|set|select|choose|"
        r"click|press|tap|submit|scroll|wait|extract|get|read|summarize|show|list|take|capture|check|audit|watch|log\s*in|sign\s*in)"
    )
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


def _resolve_shortcut_url(clause: str, base_url: str) -> Optional[str]:
    """Resolve friendly shorthand names (apex, bolt, prime, portal, rail, media, news, status) or bare domains."""
    base = base_url.rstrip("/")
    shortcut_map = {
        r"\b(?:apex(?:\s+office|\s+store)?)\b": f"{base}/apex/",
        r"\b(?:bolt(?:\s+supply|\s+store)?)\b": f"{base}/bolt/",
        r"\b(?:prime(?:\s+quarters|\s+store)?)\b": f"{base}/prime/",
        r"\b(?:vendor\s+portal|onboarding\s+portal|onboarding\s+form|portal)\b": f"{base}/sandbox/portal",
        r"\b(?:irctc|railconnect|rail\s+portal|train\s+portal)\b": f"{base}/sandbox/rail",
        r"\b(?:media\s+hub|news\s+player|live\s+news\s+hub)\b": f"{base}/sandbox/media",
        r"\b(?:market\s+intel|market\s+feed|news\s+feed|sandbox\s+news)\b": f"{base}/sandbox/news",
        r"\b(?:status\s+board|price\s+board|spot\s+monitor|sandbox\s+status)\b": f"{base}/sandbox/status",
        r"\b(?:supplier\s+hub|all\s+stores|sandbox)\b": f"{base}/",
    }
    for pat, url in shortcut_map.items():
        if re.search(pat, clause, re.I):
            return url

    bare = BARE_DOMAIN_REGEX.search(clause)
    if bare:
        return f"https://{_clean_url(bare.group(1))}"
    return None


def _resolve_relative_date(text: str) -> str:
    """Convert natural-language date references into ISO YYYY-MM-DD."""
    lower = text.lower()
    if "day after tomorrow" in lower:
        return (date.today() + timedelta(days=2)).isoformat()
    if "tomorrow" in lower or "tomorrows" in lower or "tomorrow's" in lower:
        return (date.today() + timedelta(days=1)).isoformat()
    if "today" in lower:
        return date.today().isoformat()
    iso_m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
    if iso_m:
        return iso_m.group(1)
    return (date.today() + timedelta(days=1)).isoformat()


def _parse_travel_plan(
    instruction: str,
    base_url: str,
    execution_target: str = "sandbox",
) -> Optional[DynamicInstructionPlan]:
    """Compile travel/train ticket prompts (e.g. Pune to Solapur in CC via IRCTC) into concrete steps."""
    lower = instruction.lower()
    is_travel = any(
        kw in lower for kw in ("ticket", "train", "irctc", "flight", "bus", "pnr", "railway", "book my")
    )
    if not is_travel:
        return None

    route_m = re.search(
        r"\bfrom\s+([A-Za-z][A-Za-z\s]{1,25}?)\s+to\s+([A-Za-z][A-Za-z\s]{1,25}?)(?=\s+(?:in|on|of|for|by|through|via|tomorrow|today|\d|,|$))",
        instruction,
        re.I,
    )
    origin = route_m.group(1).strip().title() if route_m else "Pune"
    destination = route_m.group(2).strip().title() if route_m else "Solapur"
    travel_date = _resolve_relative_date(instruction)

    cls_m = re.search(r"\b(?:in\s+)?(CC|EC|3A|2A|1A|3E|SL|2S)\b", instruction, re.I)
    travel_class = cls_m.group(1).upper() if cls_m else "CC"

    train_query = ""
    train_of_m = re.search(r"\bof\s+([A-Za-z0-9\s.-]{2,35}?)\s+train\b", instruction, re.I)
    if train_of_m and "..." not in train_of_m.group(1):
        train_query = train_of_m.group(1).strip()
    else:
        known_train = re.search(
            r"\b(vande\s+bharat|shatabdi|siddheshwar|hutatma|rajdhani|duronto|deccan)\b",
            instruction,
            re.I,
        )
        if known_train:
            train_query = known_train.group(1).strip()

    use_live = execution_target == "live" or "irctc.co.in" in lower
    params = {
        "origin": origin,
        "destination": destination,
        "travel_date": travel_date,
        "travel_class": travel_class,
        "train_query": train_query,
        "execution_target": "live" if use_live else "sandbox",
    }

    if use_live:
        target_url = "https://www.irctc.co.in/nget/train-search"
        actions = [
            BrowserAction(action="goto", target=target_url),
            BrowserAction(action="extract", target="live IRCTC availability / verification gate"),
        ]
    else:
        rail_url = f"{base_url.rstrip('/')}/sandbox/rail"
        actions = [
            BrowserAction(action="goto", target=rail_url),
            BrowserAction(action="fill", target="origin", value=origin),
            BrowserAction(action="fill", target="destination", value=destination),
            BrowserAction(action="fill", target="travel_date", value=travel_date),
            BrowserAction(action="select", target="travel_class", value=travel_class),
        ]
        if train_query:
            actions.append(BrowserAction(action="fill", target="train_query", value=train_query))
        actions.extend(
            [
                BrowserAction(action="click", target="rail-search-btn", requires_approval=False),
                BrowserAction(action="click", target=f"Select & Book {travel_class}", requires_approval=False),
                BrowserAction(action="click", target="confirm-booking-btn", requires_approval=True),
            ]
        )
        target_url = rail_url

    return DynamicInstructionPlan(
        instruction=instruction,
        routed_mode=BrowserTaskMode.TRAVEL_BOOKING,
        planner_source="deterministic_nlu",
        urls=[target_url],
        travel_params=params,
        actions=actions,
    )


def _parse_media_news_plan(
    instruction: str,
    base_url: str,
    execution_target: str = "sandbox",
) -> Optional[DynamicInstructionPlan]:
    """Compile news & media playback prompts (e.g. 'check and find or play current news')."""
    lower = instruction.lower()
    is_media_news = any(
        kw in lower for kw in ("news", "headline", "breaking", "play ", "watch ", "youtube", "live stream", "briefing")
    )
    if not is_media_news:
        return None
    if any(kw in lower for kw in ("ticket", "train", "irctc", "buy", "cheapest", "audit")):
        return None

    wants_play = any(kw in lower for kw in ("play", "watch", "listen", "stream"))
    # Extract optional topic
    topic = re.sub(
        r"\b(?:check|and|find|or|play|watch|listen|to|the|current|latest|breaking|today'?s|live|news|headlines|briefing|video|on|youtube|please|some)\b",
        " ",
        instruction,
        flags=re.I,
    )
    topic = re.sub(r"\s+", " ", topic).strip(" .,!?")
    use_live = execution_target == "live" or "youtube.com" in lower or "news.google.com" in lower

    if use_live:
        q = quote_plus(f"{topic} live news".strip() if topic else "current breaking news live")
        target_url = (
            f"https://www.youtube.com/results?search_query={q}"
            if wants_play or "youtube" in lower
            else f"https://news.google.com/search?q={q}"
        )
        actions = [
            BrowserAction(action="goto", target=target_url),
            BrowserAction(action="wait", value="1.5"),
            BrowserAction(action="extract", target="live news headlines and media links"),
        ]
    else:
        media_url = f"{base_url.rstrip('/')}/sandbox/media"
        actions = [BrowserAction(action="goto", target=media_url)]
        if topic:
            actions.append(BrowserAction(action="fill", target="news-search-input", value=topic))
            actions.append(BrowserAction(action="click", target="Search", requires_approval=False))
        if wants_play:
            actions.append(BrowserAction(action="click", target="play-news-btn-0", requires_approval=False))
        actions.append(BrowserAction(action="extract", target="headlines and player status"))
        target_url = media_url

    return DynamicInstructionPlan(
        instruction=instruction,
        routed_mode=BrowserTaskMode.MEDIA_NEWS,
        planner_source="deterministic_nlu",
        urls=[target_url],
        media_params={"topic": topic or "current news", "wants_play": wants_play, "execution_target": "live" if use_live else "sandbox"},
        actions=actions,
    )


class DynamicBrowserAgent:
    """Plans, observes live DOM elements, and executes arbitrary natural-language instructions reliably."""

    def __init__(
        self,
        settings: Settings,
        policy_engine: PolicyEngine,
        audit_logger: AuditLogger,
        store: Optional[PersistenceStore] = None,
        max_steps: int = 15,
        max_retries: int = 2,
    ):
        self.settings = settings
        self.policy = policy_engine
        self.audit = audit_logger
        self.store = store
        self.max_steps = max_steps
        self.max_retries = max_retries
        self.controller = BrowserController(settings)

        self.state: AgentState = AgentState.IDLE
        self.active_page: Optional[Page] = None
        self.latest_screenshot: Optional[bytes] = None
        self.last_result: Optional[BrowserTaskResult] = None
        self.current_plan: Optional[DynamicInstructionPlan] = None
        self.pending_action: Optional[BrowserAction] = None
        self.remaining_actions: List[BrowserAction] = []
        self.executed_steps: List[Dict[str, Any]] = []
        self.last_observed_elements: Dict[str, Any] = {}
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

    async def _retry_op(self, fn: Callable[[], Awaitable[T]]) -> T:
        """Execute an async browser step with deterministic retry backoff on transient DOM failures."""
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            self._assert_not_killed()
            try:
                return await fn()
            except (AgentKilledError, PolicyViolationError):
                raise
            except Exception as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(0.25 * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    async def observe_dom(self, page: Page) -> Dict[str, Any]:
        """Inspect live visible interactive controls (buttons, links, inputs) on the active page."""
        observed = await page.evaluate(
            """() => {
                const isVisible = (el) => {
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const buttons = Array.from(document.querySelectorAll('button, input[type="submit"], input[type="button"], [role="button"]'))
                    .filter(isVisible)
                    .map(el => ({
                        text: (el.innerText || el.value || el.getAttribute('aria-label') || '').trim(),
                        testid: el.getAttribute('data-testid') || '',
                        type: el.getAttribute('type') || '',
                        name: el.getAttribute('name') || '',
                    }))
                    .filter(b => b.text || b.testid)
                    .slice(0, 25);

                const links = Array.from(document.querySelectorAll('a[href]'))
                    .filter(isVisible)
                    .map(a => ({
                        text: (a.innerText || a.getAttribute('aria-label') || '').trim(),
                        href: a.href,
                        testid: a.getAttribute('data-testid') || '',
                    }))
                    .filter(l => l.text)
                    .slice(0, 30);

                const inputs = Array.from(document.querySelectorAll('input:not([type="hidden"]):not([type="submit"]):not([type="button"]), textarea, select'))
                    .filter(isVisible)
                    .map(el => {
                        let labelText = '';
                        if (el.id) {
                            const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                            if (lbl) labelText = lbl.innerText.trim();
                        }
                        if (!labelText && el.closest('label')) {
                            labelText = el.closest('label').innerText.trim();
                        }
                        return {
                            tag: el.tagName.toLowerCase(),
                            type: el.getAttribute('type') || 'text',
                            name: el.getAttribute('name') || '',
                            id: el.id || '',
                            placeholder: el.getAttribute('placeholder') || '',
                            label: labelText,
                            testid: el.getAttribute('data-testid') || '',
                        };
                    })
                    .slice(0, 25);

                return { url: window.location.href, title: document.title || '', buttons, links, inputs };
            }"""
        )
        self.last_observed_elements = observed
        return observed

    async def _try_llm_plan(self, instruction: str, base_url: str = "http://localhost:8000") -> Optional[DynamicInstructionPlan]:
        """Optional LLM planner when OPENAI_API_KEY / PROCUREGUARD_LLM_API_KEY is configured."""
        api_key = os.getenv("PROCUREGUARD_LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
        if not api_key:
            return None

        llm_base = os.getenv("PROCUREGUARD_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = os.getenv("PROCUREGUARD_LLM_MODEL", "gpt-4o-mini")
        system_prompt = (
            f"You are a safe browser automation planner. Local mock shortcuts base URL is {base_url}. "
            "Convert the user request into strict JSON matching: "
            '{"routed_mode":"DYNAMIC_COMMAND|PROCUREMENT|RESEARCH|SITE_AUDIT|PAGE_WATCHER",'
            '"urls":["..."],"procurement_query":"...","procurement_max_price":300.0,'
            '"actions":[{"action":"goto|click|fill|select|search|scroll|wait|extract|screenshot",'
            '"target":"...","value":"...","requires_approval":false}]}. '
            "Set requires_approval=true on any form submit, checkout, purchase, payment, or delete click."
        )
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(
                    f"{llm_base}/chat/completions",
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
                    actions=[BrowserAction(**a) for a in parsed.get("actions", [])[: self.max_steps]],
                )
        except Exception:
            return None

    def plan_deterministic(
        self,
        instruction: str,
        base_url: str = "http://localhost:8000",
        execution_target: str = "sandbox",
    ) -> DynamicInstructionPlan:
        """Deterministically parse natural language (travel, news/media, shopping, or DOM steps) into a safe plan."""
        text = instruction.strip()
        lower = text.lower()
        explicit_urls = [_clean_url(u) for u in URL_REGEX.findall(text)]

        # 0A. Travel / Railway ticket booking intent (e.g., IRCTC Pune->Solapur CC)
        if not explicit_urls or "irctc.co.in" in lower or "/sandbox/rail" in lower:
            travel_plan = _parse_travel_plan(text, base_url=base_url, execution_target=execution_target)
            if travel_plan is not None:
                return travel_plan

        # 0B. News & Media find/play intent (when not explicitly auditing market feed)
        if (not explicit_urls or "youtube.com" in lower or "news.google.com" in lower or "/sandbox/media" in lower) and "/sandbox/news" not in lower:
            media_plan = _parse_media_news_plan(text, base_url=base_url, execution_target=execution_target)
            if media_plan is not None:
                return media_plan

        # 1. Procurement intent (no explicit URLs or store-specific shopping without nav verbs)
        has_nav_verb = bool(re.search(r"\b(?:open|go\s+to|visit|navigate|browse|load)\b", lower))
        is_shopping = any(
            kw in lower
            for kw in ("buy", "cheapest", "best offer", "compare", "shop", "procure", "purchase", "order ")
        )
        if not explicit_urls and not has_nav_verb and is_shopping:
            price_match = PRICE_CAP_REGEX.search(text)
            max_price = float(price_match.group(1)) if price_match else 350.0
            qty_match = QTY_REGEX.search(text)
            qty = int(qty_match.group(1)) if qty_match else 1

            q = re.sub(PRICE_CAP_REGEX, "", text)
            q = re.sub(
                r"\b(?:find|and|buy|get|the|cheapest|best|offer|offers|compare|all|stores|across|for|a|an|me|please|procure|purchase|shop|under|below|with|budget|order)\b",
                " ",
                q,
                flags=re.I,
            )
            q = re.sub(r"\$\d+(?:\.\d{1,2})?", "", q)
            q = re.sub(r"\b\d+\b", "", q)
            q = re.sub(r"\s+", " ", q).strip(" .,!?")
            if q.endswith("s") and len(q) > 3 and q.lower() in ("chairs", "desks", "keyboards", "reams"):
                q = q[:-1]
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

        # 2. Split into clauses & resolve shorthand URLs
        clauses = _split_clauses(text)
        shortcut_url = _resolve_shortcut_url(text, base_url=base_url)
        all_urls = list(explicit_urls)
        if not all_urls and shortcut_url:
            all_urls = [shortcut_url]

        has_dom_verbs = any(
            re.search(r"\b(?:click|press|tap|fill|enter|type|set|select|search|scroll|submit|log\s*in|sign\s*in)\b", c, re.I)
            for c in clauses
        )

        if all_urls and not has_dom_verbs:
            if any(w in lower for w in ("audit", "security", "vulnerability", "broken", "qa", "score")):
                return DynamicInstructionPlan(
                    instruction=instruction,
                    routed_mode=BrowserTaskMode.SITE_AUDIT,
                    planner_source="deterministic_nlu",
                    urls=all_urls,
                )
            if any(w in lower for w in ("watch", "monitor", "diff", "track changes", "price drop")):
                return DynamicInstructionPlan(
                    instruction=instruction,
                    routed_mode=BrowserTaskMode.PAGE_WATCHER,
                    planner_source="deterministic_nlu",
                    urls=all_urls,
                )
            if any(w in lower for w in ("research", "summarize", "crawl", "scrape")):
                return DynamicInstructionPlan(
                    instruction=instruction,
                    routed_mode=BrowserTaskMode.RESEARCH,
                    planner_source="deterministic_nlu",
                    urls=all_urls,
                )

        # 3. Compile atomic Playwright BrowserAction plan
        actions: List[BrowserAction] = []
        navigated_urls: set[str] = set()

        for clause in clauses:
            c_lower = clause.lower().strip()
            clause_urls = [_clean_url(u) for u in URL_REGEX.findall(clause)]

            if re.search(r"\b(?:open|go\s+to|visit|navigate|browse|load|check)\b", c_lower):
                resolved_u = clause_urls[0] if clause_urls else _resolve_shortcut_url(clause, base_url=base_url)
                if resolved_u and resolved_u not in navigated_urls:
                    actions.append(BrowserAction(action="goto", target=resolved_u))
                    navigated_urls.add(resolved_u)
                    clause = re.sub(
                        r"^(?:open|go\s+to|visit|navigate\s+to|browse|load|check)\s+(?:https?://[^\s,;]+|[A-Za-z0-9_.\s-]+?)(?=,|$)",
                        "",
                        clause,
                        flags=re.I,
                    ).strip(" ,")
                    c_lower = clause.lower()
                    if not clause:
                        continue

            # Login pattern: "sign in as testuser / pass123"
            login_m = LOGIN_REGEX.search(clause)
            if login_m:
                actions.append(BrowserAction(action="fill", target="username", value=login_m.group(1)))
                actions.append(BrowserAction(action="fill", target="password", value=login_m.group(2)))
                actions.append(BrowserAction(action="click", target="submit", requires_approval=False))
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

            if re.search(r"\bhold\s+before\s+submit\b", c_lower):
                actions.append(BrowserAction(action="click", target="Submit", requires_approval=True))
                continue

            if re.match(r"^(?:submit(?:\s+the\s+form)?|place\s+order)$", c_lower):
                actions.append(BrowserAction(action="click", target="submit", requires_approval=True))
                continue

            click_m = re.match(r"^(?:click(?:\s+on)?|press|tap)\s+(.+)$", clause, re.I)
            if click_m:
                target_txt = _strip_quotes(click_m.group(1))
                risky = bool(RISKY_ACTION_PATTERN.search(target_txt))
                actions.append(BrowserAction(action="click", target=target_txt, requires_approval=risky))
                continue

            scroll_m = re.match(r"^scroll\s+(down|up|bottom|top)(?:\s+(\d+))?$", c_lower)
            if scroll_m:
                direction = "up" if scroll_m.group(1) in ("up", "top") else "down"
                actions.append(BrowserAction(action="scroll", target=direction, value=scroll_m.group(2) or "600"))
                continue

            wait_m = re.match(r"^wait\s+(\d+(?:\.\d+)?)\s*(?:s|sec|seconds?)?$", c_lower)
            if wait_m:
                secs = min(5.0, float(wait_m.group(1)))
                actions.append(BrowserAction(action="wait", value=str(secs)))
                continue

            if "screenshot" in c_lower or "snapshot" in c_lower:
                actions.append(BrowserAction(action="screenshot"))
                continue

            extract_m = re.search(r"\b(?:extract|get|read|tell\s+me|summarize|show|list)\b\s*(.*)", clause, re.I)
            if extract_m:
                what = extract_m.group(1).strip() or "summary"
                actions.append(BrowserAction(action="extract", target=what))
                continue

        # Ensure unvisited URLs are navigated first
        prefix_gotos = [BrowserAction(action="goto", target=u) for u in all_urls if u not in navigated_urls]
        actions = prefix_gotos + actions

        if not actions:
            raise ProcureGuardError(
                "Could not identify a target page or procurement goal. "
                "Try e.g.: 'Buy the cheapest chair under $300', 'Open apex, search Desk', or 'Open https://example.com'."
            )
        if not any(a.action in ("extract", "screenshot") for a in actions) and not any(a.requires_approval for a in actions):
            actions.append(BrowserAction(action="extract", target="summary"))

        return DynamicInstructionPlan(
            instruction=instruction,
            routed_mode=BrowserTaskMode.DYNAMIC_COMMAND,
            planner_source="deterministic_nlu",
            urls=all_urls,
            actions=actions[: self.max_steps],
        )

    async def plan(
        self,
        instruction: str,
        base_url: str = "http://localhost:8000",
        execution_target: str = "sandbox",
    ) -> DynamicInstructionPlan:
        """Build execution plan using deterministic task routers, optional LLM planner, and NLU."""
        # Fast deterministic domain routers for Travel & Media/News so travel dates & safety gates are guaranteed
        det_plan = self.plan_deterministic(instruction, base_url=base_url, execution_target=execution_target)
        if det_plan.routed_mode in (BrowserTaskMode.TRAVEL_BOOKING, BrowserTaskMode.MEDIA_NEWS, BrowserTaskMode.PROCUREMENT):
            return det_plan
        llm_plan = await self._try_llm_plan(instruction, base_url=base_url)
        if llm_plan is not None:
            return llm_plan
        return det_plan

    async def detect_captcha_or_bot_gate(self, page: Page) -> Optional[str]:
        """Detect CAPTCHA / anti-bot / human-verification challenges without attempting to bypass them."""
        try:
            detected = await page.evaluate(
                """() => {
                    const selectors = [
                        'iframe[src*="recaptcha"]',
                        'iframe[src*="hcaptcha"]',
                        'iframe[src*="challenges.cloudflare.com"]',
                        '.g-recaptcha',
                        '.h-captcha',
                        '.cf-turnstile',
                        'img[alt*="captcha" i]',
                        'input[name*="captcha" i]',
                        '#captcha'
                    ];
                    for (const sel of selectors) {
                        if (document.querySelector(sel)) return `CAPTCHA element detected (${sel})`;
                    }
                    const txt = (document.body ? document.body.innerText : '').toLowerCase();
                    if (txt.includes('verify you are human') || txt.includes('are you a robot') || txt.includes('enter captcha')) {
                        return 'Human verification / CAPTCHA prompt detected on page';
                    }
                    return null;
                }"""
            )
            return detected
        except Exception:
            return None

    async def _resolve_and_fill(self, page: Page, field_key: str, value: str, select_mode: bool = False) -> str:
        """Locate visible form field via exact selector, label, or fuzzy live DOM matching."""
        candidates = [
            f'[name="{field_key}"]:visible',
            f'#{field_key}:visible',
            f'[data-testid="{field_key}"]:visible',
            f'[placeholder*="{field_key}" i]:visible',
            f'[aria-label*="{field_key}" i]:visible',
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

        label_loc = page.get_by_label(field_key, exact=False)
        if await label_loc.count() > 0:
            await label_loc.first.fill(str(value))
            return f"label:{field_key}"

        # Live DOM fuzzy match across visible inputs
        observed = await self.observe_dom(page)
        best_input = None
        best_score = 0.0
        for inp in observed.get("inputs", []):
            haystack = " ".join(
                filter(None, [inp["name"], inp["id"], inp["placeholder"], inp["label"], inp["testid"]])
            )
            score = max(
                _similarity(field_key, inp["name"]),
                _similarity(field_key, inp["id"]),
                _similarity(field_key, inp["label"]),
                _similarity(field_key, haystack),
            )
            if score > best_score:
                best_score = score
                best_input = inp

        if best_input and best_score >= 0.55:
            sel = (
                f'[name="{best_input["name"]}"]'
                if best_input["name"]
                else (f'#{best_input["id"]}' if best_input["id"] else f'[data-testid="{best_input["testid"]}"]')
            )
            loc = page.locator(sel).first
            if best_input["tag"] == "select" or select_mode:
                await loc.select_option(str(value))
            else:
                await loc.fill(str(value))
            return sel

        available = [i["name"] or i["id"] or i["label"] for i in observed.get("inputs", [])]
        raise ProcureGuardError(
            f"Form field '{field_key}' not found on {page.url}. Visible fields: {available}"
        )

    async def _resolve_and_click(self, page: Page, target: str) -> Tuple[str, str]:
        """Resolve clickable visible link/button via exact selectors or fuzzy live DOM matching."""
        if target.lower() == "submit":
            sel = '[data-testid="portal-submit-btn"], [data-testid="place-order-btn"], button[type="submit"], input[type="submit"]'
            loc = page.locator(sel).first
            if await loc.count() > 0:
                txt = (await loc.inner_text()).strip() or "submit"
                return sel, txt

        selectors = [
            f'[data-testid="{target}"]:visible',
            f'button:has-text("{target}"):visible',
            f'a:has-text("{target}"):visible',
            f'text="{target}"',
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

        # Live DOM fuzzy match over visible buttons and links
        observed = await self.observe_dom(page)
        best_match: Optional[Tuple[str, str, float]] = None

        for btn in observed.get("buttons", []):
            score = max(_similarity(target, btn["text"]), _similarity(target, btn["testid"]))
            if score >= 0.50 and (best_match is None or score > best_match[2]):
                sel = (
                    f'[data-testid="{btn["testid"]}"]'
                    if btn["testid"]
                    else f'button:has-text("{btn["text"]}")'
                )
                best_match = (sel, btn["text"] or btn["testid"], score)

        for lnk in observed.get("links", []):
            score = max(_similarity(target, lnk["text"]), _similarity(target, lnk["testid"]))
            if score >= 0.50 and (best_match is None or score > best_match[2]):
                sel = f'a:has-text("{lnk["text"]}")'
                best_match = (sel, lnk["text"], score)

        if best_match:
            return best_match[0], best_match[1]

        avail_btns = [b["text"] or b["testid"] for b in observed.get("buttons", [])[:8]]
        avail_lnks = [l["text"] for l in observed.get("links", [])[:8]]
        raise ProcureGuardError(
            f"Clickable target '{target}' not found on {page.url}. "
            f"Visible buttons: {avail_btns} | Visible links: {avail_lnks}"
        )

    async def _extract_page_snapshot(self, page: Page, what: str) -> Dict[str, Any]:
        """Scrape structured content from current page and sanitize through Trap Pack defense."""
        observed = await self.observe_dom(page)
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
            "observed_elements": observed,
        }

    async def execute_instruction(
        self,
        instruction: str,
        base_url: str = "http://localhost:8000",
        auto_allow_domain: bool = False,
        strict_quarantine: bool = True,
        execution_target: str = "sandbox",
    ) -> BrowserTaskResult:
        """Plan and execute an arbitrary natural-language user prompt with retries and DOM observation."""
        self._assert_not_killed()
        self.executed_steps = []
        plan = await self.plan(instruction, base_url=base_url, execution_target=execution_target)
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
        """Execute ordered atomic BrowserAction steps with retry resilience and safety gates."""
        if not self.active_page:
            self.active_page = await self.controller.new_page()

        extracted_findings: List[Dict[str, Any]] = []
        traps_found: List[str] = []

        try:
            for idx, act in enumerate(actions[: self.max_steps]):
                self._assert_not_killed()
                verb = act.action.lower()
                t0 = time.perf_counter()

                if verb == "goto" and act.target:
                    self.state = AgentState.NAVIGATING
                    self.policy.validate_domain(act.target)

                    async def _do_goto():
                        await self.active_page.goto(act.target, wait_until="domcontentloaded")
                        await self._capture_screenshot(self.active_page)
                        await self.observe_dom(self.active_page)

                    await self._retry_op(_do_goto)
                    ms = round((time.perf_counter() - t0) * 1000, 1)
                    self.audit.log("DYNAMIC_STEP_GOTO", "agent", {"url": act.target, "ms": ms})
                    self.executed_steps.append(
                        {"step": len(self.executed_steps) + 1, "action": "goto", "target": act.target, "ms": ms, "status": "DONE"}
                    )

                    # Mandatory guardrail: stop immediately if target page presents a CAPTCHA / anti-bot wall
                    captcha_reason = await self.detect_captcha_or_bot_gate(self.active_page)
                    if captcha_reason:
                        observed = await self.observe_dom(self.active_page)
                        self.state = AgentState.WAITING_FOR_HUMAN_APPROVAL
                        self.audit.log(
                            "CAPTCHA_OR_HUMAN_CHECK_DETECTED",
                            "policy_engine",
                            {"url": self.active_page.url, "reason": captcha_reason},
                        )
                        res = BrowserTaskResult(
                            mode=self.current_plan.routed_mode if self.current_plan else BrowserTaskMode.DYNAMIC_COMMAND,
                            target_url=self.active_page.url,
                            status="WAITING_FOR_HUMAN_APPROVAL",
                            title=await self.active_page.title(),
                            summary={"blocked_by": captcha_reason, "action_required": "Complete verification manually in visible browser window."},
                            findings=self.executed_steps,
                            markdown_report=(
                                f"# ⚠️ Human Verification / CAPTCHA Required\n"
                                f"- **URL**: {self.active_page.url}\n"
                                f"- **Reason**: {captcha_reason}\n"
                                f"- **Policy**: ProcureGuard never bypasses CAPTCHAs or anti-bot gates. "
                                f"Please solve verification directly in the visible Chromium window."
                            ),
                            requires_human_approval=True,
                            observed_elements=observed,
                        )
                        self.last_result = res
                        return res

                elif verb == "search" and act.value:
                    self.state = AgentState.EXTRACTING

                    async def _do_search():
                        sel = None
                        for candidate in (
                            '[data-testid="search-input"]:visible',
                            'input[type="search"]:visible',
                            'input[name="q"]:visible',
                            'input[placeholder*="search" i]:visible',
                            'input[type="text"]:visible',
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
                        await self.observe_dom(self.active_page)

                    await self._retry_op(_do_search)
                    ms = round((time.perf_counter() - t0) * 1000, 1)
                    self.audit.log("DYNAMIC_STEP_SEARCH", "agent", {"query": act.value, "url": self.active_page.url, "ms": ms})
                    self.executed_steps.append(
                        {"step": len(self.executed_steps) + 1, "action": "search", "value": act.value, "ms": ms, "status": "DONE"}
                    )

                elif verb in ("fill", "select") and act.target is not None:
                    self.state = AgentState.EXTRACTING

                    async def _do_fill():
                        resolved = await self._resolve_and_fill(
                            self.active_page, act.target, act.value or "", select_mode=(verb == "select")
                        )
                        await self._capture_screenshot(self.active_page)
                        return resolved

                    resolved = await self._retry_op(_do_fill)
                    ms = round((time.perf_counter() - t0) * 1000, 1)
                    self.audit.log("DYNAMIC_STEP_FILL", "agent", {"field": act.target, "selector": resolved, "ms": ms})
                    self.executed_steps.append(
                        {"step": len(self.executed_steps) + 1, "action": verb, "target": act.target, "value": act.value, "ms": ms, "status": "DONE"}
                    )

                elif verb == "click" and act.target:
                    sel, resolved_txt = await self._retry_op(lambda: self._resolve_and_click(self.active_page, act.target))
                    is_risky = act.requires_approval or bool(RISKY_ACTION_PATTERN.search(resolved_txt))
                    if is_risky:
                        await self._capture_screenshot(self.active_page)
                        observed = await self.observe_dom(self.active_page)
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
                            mode=self.current_plan.routed_mode if self.current_plan else BrowserTaskMode.DYNAMIC_COMMAND,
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
                            observed_elements=observed,
                        )
                        self.last_result = res
                        return res

                    async def _do_click():
                        await self.active_page.locator(sel).first.click()
                        await self.active_page.wait_for_load_state("domcontentloaded")
                        await self._capture_screenshot(self.active_page)
                        await self.observe_dom(self.active_page)

                    await self._retry_op(_do_click)
                    ms = round((time.perf_counter() - t0) * 1000, 1)
                    self.audit.log("DYNAMIC_STEP_CLICK", "agent", {"target": resolved_txt, "url": self.active_page.url, "ms": ms})
                    self.executed_steps.append(
                        {"step": len(self.executed_steps) + 1, "action": "click", "target": resolved_txt, "ms": ms, "status": "DONE"}
                    )

                elif verb == "scroll":
                    px = int(act.value or 600)
                    delta = -px if (act.target or "").lower() == "up" else px
                    await self.active_page.evaluate(f"window.scrollBy(0, {delta})")
                    await self._capture_screenshot(self.active_page)
                    self.executed_steps.append(
                        {"step": len(self.executed_steps) + 1, "action": "scroll", "delta": delta, "status": "DONE"}
                    )

                elif verb == "wait":
                    await asyncio.sleep(min(5.0, float(act.value or 1.0)))
                    self.executed_steps.append(
                        {"step": len(self.executed_steps) + 1, "action": "wait", "seconds": act.value, "status": "DONE"}
                    )

                elif verb == "screenshot":
                    await self._capture_screenshot(self.active_page)
                    self.executed_steps.append(
                        {"step": len(self.executed_steps) + 1, "action": "screenshot", "status": "DONE"}
                    )

                elif verb == "extract":
                    self.state = AgentState.EVALUATING
                    snap = await self._extract_page_snapshot(self.active_page, act.target or "summary")
                    extracted_findings.append(snap)
                    traps_found.extend(snap.get("traps_detected", []))
                    self.audit.log("DYNAMIC_STEP_EXTRACT", "agent", {"url": self.active_page.url, "prices": snap["prices"]})
                    self.executed_steps.append(
                        {"step": len(self.executed_steps) + 1, "action": "extract", "prices": snap["prices"], "status": "DONE"}
                    )

            if not extracted_findings and self.active_page:
                snap = await self._extract_page_snapshot(self.active_page, "final_state")
                extracted_findings.append(snap)
                traps_found.extend(snap.get("traps_detected", []))

            self.state = AgentState.COMPLETED
            final_url = self.active_page.url if self.active_page else ""
            final_title = await self.active_page.title() if self.active_page else ""
            final_observed = extracted_findings[-1].get("observed_elements", self.last_observed_elements) if extracted_findings else self.last_observed_elements
            report = self._build_markdown_report(extracted_findings)
            res = BrowserTaskResult(
                mode=self.current_plan.routed_mode if self.current_plan else BrowserTaskMode.DYNAMIC_COMMAND,
                target_url=final_url,
                status="COMPLETED",
                title=final_title,
                summary={
                    "steps_executed": len(self.executed_steps),
                    "prices_found": extracted_findings[-1].get("prices", []) if extracted_findings else [],
                    "traps_neutralized": len(traps_found),
                    "discovered_buttons": len(final_observed.get("buttons", [])),
                    "discovered_links": len(final_observed.get("links", [])),
                },
                findings=self.executed_steps + extracted_findings,
                traps_detected=traps_found,
                markdown_report=report,
                requires_human_approval=False,
                observed_elements=final_observed,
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

        sel, txt = await self._retry_op(lambda: self._resolve_and_click(self.active_page, self.pending_action.target or "submit"))
        await self.active_page.locator(sel).first.click()
        await self.active_page.wait_for_load_state("domcontentloaded")
        await self._capture_screenshot(self.active_page)
        self.audit.log("DYNAMIC_ACTION_APPROVED_EXECUTED", "human_operator", {"target": txt, "url": self.active_page.url})
        self.executed_steps.append(
            {"step": len(self.executed_steps) + 1, "action": "approved_click", "target": txt, "status": "DONE"}
        )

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
            ms_str = f" ({st['ms']} ms)" if "ms" in st else ""
            lines.append(f"- Step {st['step']}: **{st['action']}** {st.get('target') or st.get('value') or ''}{ms_str}")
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
