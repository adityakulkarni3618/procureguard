"""Live Monitoring Dashboard, Universal Browser Command Center, i18n, Scheduler, and SSE Telemetry."""

import asyncio
import json
from pathlib import Path
from typing import AsyncGenerator, Dict, List, Optional
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from procureguard.approval.token_manager import ApprovalToken, TokenManager
from procureguard.audit.chain import AuditLogger, AuditRecord, verify_records_chain
from procureguard.browser.agent import ProcureGuardAgent
from procureguard.browser.dynamic import DynamicBrowserAgent
from procureguard.browser.universal import UniversalBrowserAgent
from procureguard.config.settings import Settings
from procureguard.core.exceptions import UnauthorizedVendorError
from procureguard.core.models import (
    AgentState,
    BrowserTaskMode,
    BrowserTaskRequest,
    DynamicInstructionRequest,
    ProcurementRequest,
)
from procureguard.monitoring.i18n import TRANSLATIONS
from procureguard.policy.engine import PolicyEngine
from procureguard.scheduler.runner import ProcurementScheduler
from procureguard.storage.store import PersistenceStore

dashboard_app = FastAPI(title="ProcureGuard Universal Browser Monitor", version="0.4.0")


class DispatchPayload(BaseModel):
    query: str
    max_price: float = 300.0
    max_total_budget: float = 600.0
    quantity: int = 1
    strict_quarantine: bool = True
    suppliers_base_url: Optional[str] = None


class BrowsePayload(BaseModel):
    mode: BrowserTaskMode
    urls: List[str] = Field(min_length=1)
    fields: Dict[str, str] = Field(default_factory=dict)
    submit_selector: Optional[str] = None
    strict_quarantine: bool = True
    auto_allow_domain: bool = False


class DomainAllowPayload(BaseModel):
    domain: str


class WatchlistPayload(BaseModel):
    query: str
    max_price: float = 300.0
    quantity: int = 1
    interval_seconds: int = 60


class RejectPayload(BaseModel):
    reason: str = "Rejected by human operator at approval gate"


class DashboardContext:
    def __init__(self):
        self.settings = Settings()
        self.default_allowed_domains = list(self.settings.allowed_domains)
        self.audit = AuditLogger(self.settings.audit_log_path)
        self._orig_audit_log = self.audit.log
        db_path = Path(self.settings.audit_log_path).parent / "procureguard.db"
        self.store = PersistenceStore(db_path=db_path)
        self.policy = PolicyEngine(self.settings, self.audit)
        self.agent: Optional[ProcureGuardAgent] = None
        self.universal_agent: Optional[UniversalBrowserAgent] = None
        self.dynamic_agent: Optional[DynamicBrowserAgent] = None
        self.active_approval_kind: Optional[str] = None  # "PROCUREMENT" | "FORM" | "DYNAMIC"
        self.last_screenshot_source: str = "procurement"
        self.token_manager = TokenManager()
        self.sse_subscribers: List[asyncio.Queue] = []
        self.pending_approval_token: Optional[str] = None
        self.pending_token_record: Optional[ApprovalToken] = None
        self.active_run_id: Optional[int] = None
        self.is_killed: bool = False
        self.simulated_tamper_active: bool = False
        self.tampered_records: Optional[List[AuditRecord]] = None
        self.scheduler = ProcurementScheduler(self.store, self._scheduled_dispatch, poll_interval_seconds=5.0)

    def hook_audit_sse(self) -> None:
        """Install clean non-stacking SSE audit forwarder."""
        def hooked_log(event_type: str, actor: str, p: Optional[dict] = None) -> AuditRecord:
            rec = self._orig_audit_log(event_type, actor, p)
            self.broadcast(
                "agent_event",
                {"event_type": event_type, "actor": actor, "payload": p or {}, "hash": rec.hash},
            )
            return rec
        self.audit.log = hooked_log

    def broadcast(self, event_type: str, data: dict) -> None:
        """Push real-time event to all connected dashboard SSE streams."""
        message = f"event: {event_type}\ndata: {JSONResponse(data).body.decode()}\n\n"
        for queue in list(self.sse_subscribers):
            try:
                queue.put_nowait(message)
            except Exception:
                self.sse_subscribers.remove(queue)

    def _is_busy(self) -> bool:
        busy_states = {
            AgentState.NAVIGATING,
            AgentState.EXTRACTING,
            AgentState.EVALUATING,
            AgentState.ADDING_TO_CART,
            AgentState.WAITING_FOR_HUMAN_APPROVAL,
        }
        if self.agent and self.agent.state in busy_states:
            return True
        if self.universal_agent and self.universal_agent.state in busy_states:
            return True
        if self.dynamic_agent and self.dynamic_agent.state in busy_states:
            return True
        return False

    async def _scheduled_dispatch(self, query: str, max_price: float, quantity: int) -> bool:
        """Scheduler callback dispatching a background run when idle."""
        if self._is_busy():
            return False
        await start_procurement_worker(
            DispatchPayload(
                query=query,
                max_price=max_price,
                max_total_budget=max(500.0, max_price * quantity + 100.0),
                quantity=quantity,
            )
        )
        return True


ctx = DashboardContext()


async def start_procurement_worker(payload: DispatchPayload) -> int:
    """Shared worker launcher for manual dispatch and scheduled watchlist triggers."""
    ctx.is_killed = False
    ctx.pending_approval_token = None
    ctx.pending_token_record = None
    ctx.active_approval_kind = "PROCUREMENT"
    ctx.last_screenshot_source = "procurement"
    effective_total = max(payload.max_total_budget, payload.max_price * payload.quantity)

    run_settings = ctx.settings.model_copy(
        update={
            "max_item_price": payload.max_price,
            "max_total_budget": effective_total,
            "enable_injection_defense": payload.strict_quarantine,
        }
    )
    ctx.policy = PolicyEngine(run_settings, ctx.audit)
    req = ProcurementRequest(
        query=payload.query,
        max_price_per_unit=payload.max_price,
        quantity=payload.quantity,
    )
    ctx.agent = ProcureGuardAgent(run_settings, ctx.policy, ctx.audit)
    run_id = ctx.store.create_run(payload.query, payload.max_price, payload.quantity)
    ctx.active_run_id = run_id
    ctx.hook_audit_sse()

    async def run_worker():
        try:
            target_base_url = payload.suppliers_base_url or f"http://localhost:{ctx.settings.mock_suppliers_port}"
            winning = await ctx.agent.execute_procurement_run(
                request=req,
                base_url=target_base_url,
            )
            token_rec = ctx.token_manager.issue_token(winning.vendor_name, winning.total_landed_cost)
            ctx.pending_approval_token = token_rec.token
            ctx.pending_token_record = token_rec
            ctx.store.update_run(
                run_id=run_id,
                status=str(ctx.agent.state.value),
                winning_sku=winning.id,
                winning_vendor=winning.vendor_name,
                landed_cost=ctx.agent.cart_state.grand_total if ctx.agent.cart_state else winning.total_landed_cost,
                savings_amount=ctx.agent.estimated_savings,
                candidates_count=len(ctx.agent.extracted_listings),
                traps_blocked=len(ctx.policy.quarantined_items),
                evaluation_matrix=ctx.agent.evaluation_matrix,
            )
            ctx.broadcast(
                "agent_event",
                {
                    "event_type": "TOKEN_ISSUED",
                    "actor": "token_manager",
                    "payload": {
                        "token_prefix": token_rec.token[:12] + "...",
                        "expires_at": token_rec.expires_at.isoformat(),
                    },
                },
            )
        except Exception as e:
            status_str = "KILLED" if ctx.is_killed else "FAILED"
            ctx.store.update_run(
                run_id=run_id,
                status=status_str,
                candidates_count=len(ctx.agent.extracted_listings) if ctx.agent else 0,
                traps_blocked=len(ctx.policy.quarantined_items),
                evaluation_matrix=ctx.agent.evaluation_matrix if ctx.agent else [],
            )
            ctx.broadcast("agent_event", {"event_type": "ERROR", "actor": "system", "payload": {"error": str(e)}})

    asyncio.create_task(run_worker())
    return run_id


PLACEHOLDER_VIEWPORT_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="800" height="450" viewBox="0 0 800 450">
  <defs>
    <linearGradient id="bg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#0f172a"/>
      <stop offset="100%" stop-color="#020617"/>
    </linearGradient>
    <radialGradient id="radar" cx="50%" cy="50%" r="50%">
      <stop offset="0%" stop-color="#0284c7" stop-opacity="0.3"/>
      <stop offset="100%" stop-color="#0284c7" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect width="800" height="450" fill="url(#bg)"/>
  <circle cx="400" cy="225" r="140" fill="none" stroke="#1e293b" stroke-width="2"/>
  <circle cx="400" cy="225" r="90" fill="none" stroke="#1e293b" stroke-width="2"/>
  <circle cx="400" cy="225" r="40" fill="none" stroke="#1e293b" stroke-width="2"/>
  <circle cx="400" cy="225" r="140" fill="url(#radar)"/>
  <line x1="240" y1="225" x2="560" y2="225" stroke="#334155" stroke-dasharray="4"/>
  <line x1="400" y1="65" x2="400" y2="385" stroke="#334155" stroke-dasharray="4"/>
  <circle cx="400" cy="225" r="6" fill="#38bdf8"/>
  <text x="400" y="275" font-family="monospace" font-size="16" fill="#38bdf8" text-anchor="middle" font-weight="bold">
    PROCUREGUARD VIEWPORT STANDBY
  </text>
  <text x="400" y="300" font-family="monospace" font-size="12" fill="#64748b" text-anchor="middle">
    Universal Autonomous Browser Engine Awaiting Dispatch
  </text>
</svg>"""


@dashboard_app.get("/", response_class=HTMLResponse)
def index():
    translations_json = json.dumps(TRANSLATIONS, ensure_ascii=False)
    suppliers_port = ctx.settings.mock_suppliers_port
    return f"""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>ProcureGuard Live Safety Monitor</title>
  <style>
    :root, [data-theme="dark"] {{
      --bg: #090d16;
      --card-bg: #111827;
      --header-bg: #0d1322;
      --border: #1f2937;
      --border-subtle: #1e293b;
      --primary: #38bdf8;
      --primary-hover: #0284c7;
      --danger: #ef4444;
      --danger-hover: #dc2626;
      --success: #10b981;
      --warning: #f59e0b;
      --text: #f3f4f6;
      --text-muted: #94a3b8;
      --input-bg: #1e293b;
      --log-bg: #030712;
      --card-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.4);
    }}
    [data-theme="light"] {{
      --bg: #f8fafc;
      --card-bg: #ffffff;
      --header-bg: #ffffff;
      --border: #e2e8f0;
      --border-subtle: #f1f5f9;
      --primary: #0284c7;
      --primary-hover: #0369a1;
      --danger: #dc2626;
      --danger-hover: #b91c1c;
      --success: #059669;
      --warning: #d97706;
      --text: #0f172a;
      --text-muted: #64748b;
      --input-bg: #f1f5f9;
      --log-bg: #f8fafc;
      --card-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Segoe UI", sans-serif; transition: background-color 0.2s ease, border-color 0.2s ease, color 0.2s ease; }}
    body {{ background: var(--bg); color: var(--text); padding: 1.5rem; line-height: 1.5; }}
    header {{ display: flex; justify-content: space-between; align-items: center; border: 1px solid var(--border); margin-bottom: 1.25rem; background: var(--header-bg); border-radius: 8px; padding: 1.15rem 1.25rem; gap: 1rem; flex-wrap: wrap; }}
    .badge {{ padding: 0.35rem 0.85rem; border-radius: 9999px; font-weight: 700; font-size: 0.82rem; display: inline-flex; align-items: center; gap: 0.4rem; }}
    .badge-idle {{ background: #374151; color: #cbd5e1; }}
    .badge-running {{ background: #0369a1; color: #bae6fd; }}
    .badge-waiting {{ background: #854d0e; color: #fef08a; animation: pulse 1.5s infinite; }}
    .badge-killed, .badge-rejected {{ background: #991b1b; color: #fecaca; }}
    .badge-completed {{ background: #065f46; color: #a7f3d0; }}
    @keyframes pulse {{ 0%, 100% {{ opacity: 1; }} 50% {{ opacity: 0.6; }} }}
    .btn {{ background: var(--primary); color: #0f172a; border: none; padding: 0.55rem 1.1rem; border-radius: 6px; font-weight: 700; cursor: pointer; display: inline-flex; align-items: center; gap: 0.4rem; text-decoration: none; }}
    .btn:hover {{ background: var(--primary-hover); color: white; }}
    .btn-secondary {{ background: var(--input-bg); color: var(--text); border: 1px solid var(--border); }}
    .btn-secondary:hover {{ border-color: var(--primary); color: var(--text); }}
    .btn-danger {{ background: var(--danger); color: white; }}
    .btn-danger:hover {{ background: var(--danger-hover); }}
    .btn-success {{ background: var(--success); color: white; }}
    .btn-sm {{ padding: 0.35rem 0.7rem; font-size: 0.75rem; }}
    .grid {{ display: grid; grid-template-columns: 2.15fr 1fr; gap: 1.25rem; }}
    @media (max-width: 1024px) {{ .grid {{ grid-template-columns: 1fr; }} }}
    .card {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: 8px; padding: 1.2rem; margin-bottom: 1.25rem; box-shadow: var(--card-shadow); }}
    h2 {{ font-size: 1.02rem; color: var(--text); margin-bottom: 0.9rem; display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; flex-wrap: wrap; }}
    #log-stream {{ height: 220px; overflow-y: auto; background: var(--log-bg); padding: 0.75rem; border-radius: 6px; font-size: 0.8rem; border: 1px solid var(--border); }}
    .log-entry {{ margin-bottom: 0.35rem; border-bottom: 1px solid var(--border-subtle); padding-bottom: 0.2rem; word-break: break-word; }}
    .hash-chain {{ font-size: 0.75rem; color: var(--text-muted); }}
    .input-field {{ background: var(--input-bg); border: 1px solid var(--border); color: var(--text); padding: 0.55rem; border-radius: 4px; width: 100%; }}
    .kpi-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 1rem; margin-bottom: 1.25rem; }}
    @media (max-width: 768px) {{ .kpi-grid {{ grid-template-columns: repeat(2, 1fr); }} }}
    .kpi-card {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: 8px; padding: 0.9rem; text-align: center; box-shadow: var(--card-shadow); }}
    .kpi-val {{ font-size: 1.3rem; font-weight: 700; color: var(--primary); }}
    .kpi-lbl {{ font-size: 0.72rem; color: var(--text-muted); text-transform: uppercase; margin-top: 0.2rem; }}
    .slider-container {{ margin: 0.35rem 0; }}
    .slider-lbl {{ display: flex; justify-content: space-between; font-size: 0.78rem; color: var(--text-muted); margin-bottom: 0.2rem; }}
    .viewport-preview {{ width: 100%; height: 220px; background: #020617; border-radius: 6px; overflow: hidden; position: relative; border: 1px solid var(--border); }}
    .viewport-img {{ width: 100%; height: 100%; object-fit: contain; }}
    .stepper {{ display: grid; grid-template-columns: repeat(6, 1fr); gap: 0.5rem; margin-bottom: 1.25rem; }}
    .step {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: 6px; padding: 0.5rem; text-align: center; font-size: 0.72rem; color: var(--text-muted); font-weight: 600; }}
    .step.active {{ border-color: var(--primary); color: var(--primary); box-shadow: 0 0 0 1px var(--primary); }}
    .step.done {{ border-color: var(--success); color: var(--success); }}
    .step.halted {{ border-color: var(--warning); color: var(--warning); }}
    .chip {{ background: var(--input-bg); color: var(--text-muted); border: 1px solid var(--border); border-radius: 9999px; padding: 0.2rem 0.65rem; font-size: 0.74rem; cursor: pointer; }}
    .chip:hover {{ border-color: var(--primary); color: var(--primary); }}
    .mode-tabs {{ display: flex; gap: 0.5rem; flex-wrap: wrap; margin-bottom: 1rem; border-bottom: 1px solid var(--border); padding-bottom: 0.75rem; }}
    .mode-tab {{ background: var(--input-bg); color: var(--text-muted); border: 1px solid var(--border); padding: 0.45rem 0.85rem; border-radius: 6px; cursor: pointer; font-weight: 600; font-size: 0.8rem; }}
    .mode-tab.active {{ background: var(--primary); color: #0f172a; border-color: var(--primary); }}
    .mode-pane {{ display: none; }}
    .mode-pane.active {{ display: block; }}
    table.matrix {{ width: 100%; border-collapse: collapse; font-size: 0.78rem; }}
    table.matrix th, table.matrix td {{ padding: 0.5rem; border-bottom: 1px solid var(--border); text-align: left; }}
    table.matrix th {{ color: var(--text-muted); font-weight: 600; background: var(--input-bg); }}
    .tag {{ display: inline-block; padding: 0.15rem 0.45rem; border-radius: 4px; font-size: 0.7rem; font-weight: 700; }}
    .tag-win {{ background: #065f46; color: #a7f3d0; }}
    .tag-trap {{ background: #7f1d1d; color: #fecaca; }}
    .tag-warn {{ background: #78350f; color: #fde68a; }}
    .tag-muted {{ background: var(--input-bg); color: var(--text-muted); }}
    pre.report-box {{ background: var(--log-bg); border: 1px solid var(--border); padding: 0.85rem; border-radius: 6px; font-size: 0.78rem; white-space: pre-wrap; max-height: 240px; overflow-y: auto; color: var(--text); }}
  </style>
</head>
<body>
  <header>
    <div>
      <h1 style="font-size: 1.28rem; display: flex; align-items: center; gap: 0.5rem;">
        <span>🛡️</span> <span id="t-title">ProcureGuard Universal Browser Agent</span>
      </h1>
      <div id="t-subtitle" style="font-size: 0.78rem; color: var(--text-muted); margin-top: 0.2rem;">
        Autonomous Multi-Domain Browser Agent · Procurement, Research, Forms, Audits & Monitoring
      </div>
    </div>
    <div style="display: flex; gap: 0.6rem; align-items: center; flex-wrap: wrap;">
      <select id="lang-select" onchange="changeLanguage(this.value)" class="input-field" style="width: auto; padding: 0.4rem 0.75rem; font-size: 0.82rem;">
        <option value="en">🇺🇸 English</option>
        <option value="es">🇪🇸 Español</option>
        <option value="hi">🇮🇳 हिन्दी (Hindi)</option>
        <option value="de">🇩🇪 Deutsch</option>
        <option value="fr">🇫🇷 Français</option>
        <option value="ja">🇯🇵 日本語</option>
      </select>
      <button id="theme-btn" onclick="toggleTheme()" class="btn btn-secondary btn-sm">🌙 Dark</button>
      <button id="sound-btn" onclick="toggleSound()" class="btn btn-secondary btn-sm">🔊 Audio</button>
      <span id="agent-state-badge" class="badge badge-idle" data-testid="live-state-badge">STATE: IDLE</span>
      <button onclick="triggerKillSwitch()" class="btn btn-danger" data-testid="emergency-kill-btn">
        🛑 <span id="t-emergency-kill">EMERGENCY KILL SWITCH</span>
      </button>
    </div>
  </header>

  <!-- 6-Stage Pipeline Stepper -->
  <div class="stepper" id="pipeline-stepper">
    <div class="step" data-step="NAVIGATING">1. NAVIGATE</div>
    <div class="step" data-step="EXTRACTING">2. EXTRACT / FILL</div>
    <div class="step" data-step="EVALUATING">3. SANITIZE & AUDIT</div>
    <div class="step" data-step="ADDING_TO_CART">4. PREPARE ACTION</div>
    <div class="step" data-step="WAITING_FOR_HUMAN_APPROVAL">5. APPROVAL GATE</div>
    <div class="step" data-step="COMPLETED">6. COMPLETED</div>
  </div>

  <!-- Dynamic KPI Ribbon -->
  <div class="kpi-grid">
    <div class="kpi-card">
      <div class="kpi-val" id="kpi-stores-val">5 Modes</div>
      <div class="kpi-lbl" id="t-kpi-vendors">Active Engine</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-val" id="kpi-savings-val">$0.00</div>
      <div class="kpi-lbl" id="t-kpi-savings">Est. Savings</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-val" id="kpi-verified-val">100% Intact</div>
      <div class="kpi-lbl" id="t-kpi-verified">Verified Integrity</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-val" id="kpi-traps-val">0 Blocked</div>
      <div class="kpi-lbl" id="t-kpi-guardrails">Traps Neutralized</div>
    </div>
  </div>

  <div class="grid">
    <div>
      <!-- Universal Browser Command Center -->
      <div class="card">
        <h2 id="t-run-controller">Universal Browser Command Center</h2>

        <div class="mode-tabs" id="mode-tabs">
          <button class="mode-tab active" onclick="switchMode('DYNAMIC', this)">🗣️ Dynamic Prompt</button>
          <button class="mode-tab" onclick="switchMode('PROCUREMENT', this)">🛒 Procurement</button>
          <button class="mode-tab" onclick="switchMode('RESEARCH', this)">🔍 Web Research</button>
          <button class="mode-tab" onclick="switchMode('FORM_WORKFLOW', this)">📝 Form Auto-Fill</button>
          <button class="mode-tab" onclick="switchMode('SITE_AUDIT', this)">🛡️ Security & QA Audit</button>
          <button class="mode-tab" onclick="switchMode('PAGE_WATCHER', this)">👁️ Page Watcher</button>
        </div>

        <!-- Mode 0: Dynamic Natural-Language Prompt ("Tell Agent Anything") -->
        <div id="pane-DYNAMIC" class="mode-pane active">
          <p style="font-size:0.8rem; color:var(--text-muted); margin-bottom:0.55rem;">
            Tell the browser agent what to do in plain English (book train tickets, find &amp; play current news, compare stores, fill forms, audit security, or browse live sites). Financial, booking, CAPTCHA, and submit steps always pause for human control.
          </p>
          <div style="display:flex; gap:0.4rem; flex-wrap:wrap; margin-bottom:0.6rem;">
            <button class="chip" onclick="setDynamicPrompt('Go and book my tomorrow\\'s ticket from Pune to Solapur in CC of Vande Bharat train through IRCTC')">🚆 Book Pune→Solapur (CC)</button>
            <button class="chip" onclick="setDynamicPrompt('Check and find or play current news')">📺 Find &amp; Play News</button>
            <button class="chip" onclick="setDynamicPrompt('Buy the cheapest chair under $300')">🛒 Buy cheapest chair &lt;$300</button>
            <button class="chip" onclick="setDynamicPrompt('Open apex, search Desk, click Motorized Desk, and extract price')">🔎 Find Desk on Apex</button>
            <button class="chip" onclick="setDynamicPrompt('Open portal, fill vendor_name=Nova AI, budget=480, notes=Automated setup, click Submit Onboarding Request')">📝 Fill Portal Form</button>
            <button class="chip" onclick="setDynamicPrompt('Visit status board, click Simulate Live Price Drop, and extract prices')">⚡ Price Drop &amp; Read</button>
            <button class="chip" onclick="setDynamicPrompt('Audit market feed for security traps')">🛡️ Audit Traps</button>
          </div>
          <textarea id="dynamic-instruction-input" rows="2" class="input-field" placeholder="e.g. Book tomorrow's ticket from Pune to Solapur in CC of Vande Bharat train through IRCTC, or Play current news..." style="margin-bottom:0.55rem;">Go and book my tomorrow's ticket from Pune to Solapur in CC of Vande Bharat train through IRCTC</textarea>
          <div style="display:flex; gap:0.65rem; align-items:center; flex-wrap:wrap; margin-bottom:0.75rem;">
            <button onclick="dispatchDynamic()" class="btn" data-testid="dispatch-dynamic-btn">🗣️ Execute Prompt</button>
            <button onclick="previewDynamicPlan()" class="btn btn-secondary btn-sm">🧭 Preview Plan</button>
            <select id="dynamic-target-sel" class="input-field" style="width:auto; padding:0.25rem 0.5rem; font-size:0.76rem;" title="Choose Local Sandbox or Live External Web">
              <option value="sandbox" selected>🧪 Local Sandboxes (Safe &amp; Deterministic)</option>
              <option value="live">🌐 Live Web (Real IRCTC / YouTube / News)</option>
            </select>
            <label style="font-size:0.76rem; display:flex; align-items:center; gap:0.35rem; cursor:pointer;">
              <input type="checkbox" id="dynamic-auto-allow" checked> Auto-Allow Domain
            </label>
            <label style="font-size:0.76rem; display:flex; align-items:center; gap:0.35rem; cursor:pointer;" title="Launch visible Chromium window on desktop">
              <input type="checkbox" id="dynamic-headed-chk"> 👁️ Show Browser Window
            </label>
            <label style="font-size:0.76rem; display:flex; align-items:center; gap:0.3rem;">
              Retries:
              <select id="dynamic-retries-sel" class="input-field" style="width:auto; padding:0.2rem 0.4rem; font-size:0.74rem;">
                <option value="2" selected>2</option>
                <option value="3">3</option>
                <option value="1">1</option>
                <option value="0">0</option>
              </select>
            </label>
          </div>
        </div>

        <!-- Mode 1: Multi-Store Procurement -->
        <div id="pane-PROCUREMENT" class="mode-pane">
          <div style="display: flex; gap: 0.4rem; flex-wrap: wrap; margin-bottom: 0.7rem;">
            <button class="chip" onclick="setPreset('Chair', 300)">🪑 Chair</button>
            <button class="chip" onclick="setPreset('Desk', 350)">🖥️ Desk</button>
            <button class="chip" onclick="setPreset('Keyboard', 150)">⌨️ Keyboard</button>
            <button class="chip" onclick="setPreset('Paper', 100)">📄 Paper</button>
          </div>
          <div style="display: grid; grid-template-columns: 2fr 80px 100px auto; gap: 0.65rem; margin-bottom: 0.75rem;">
            <input type="text" id="query-input" value="Chair" class="input-field" placeholder="Search Query">
            <input type="number" id="qty-input" value="1" min="1" max="10" class="input-field" placeholder="Qty">
            <input type="number" id="price-input" value="300" class="input-field" placeholder="Max $">
            <button onclick="dispatchRun()" class="btn" data-testid="dispatch-run-btn">
              🚀 <span id="t-dispatch-btn">Dispatch Procurement Run</span>
            </button>
          </div>
          <div style="display: grid; grid-template-columns: 1fr 1fr auto; gap: 1rem; align-items: center; background: var(--input-bg); padding: 0.7rem; border-radius: 6px; border: 1px solid var(--border); margin-bottom: 0.75rem;">
            <div class="slider-container">
              <div class="slider-lbl">
                <span>Single-Item Price Cap</span>
                <span id="slider-price-val" style="font-weight: 700; color: var(--primary);">$300</span>
              </div>
              <input type="range" id="slider-price" min="50" max="1000" step="10" value="300" oninput="updatePriceSlider(this.value)" style="width: 100%;">
            </div>
            <div class="slider-container">
              <div class="slider-lbl">
                <span>Total Budget Limit</span>
                <span id="slider-budget-val" style="font-weight: 700; color: var(--primary);">$600</span>
              </div>
              <input type="range" id="slider-budget" min="100" max="2500" step="50" value="600" oninput="updateBudgetSlider(this.value)" style="width: 100%;">
            </div>
            <label style="font-size: 0.78rem; display: flex; align-items: center; gap: 0.4rem; cursor: pointer;">
              <input type="checkbox" id="strict-quarantine-chk" checked> Trap Shield
            </label>
          </div>
        </div>

        <!-- Mode 2: Web Research & Intel -->
        <div id="pane-RESEARCH" class="mode-pane">
          <p style="font-size:0.8rem; color:var(--text-muted); margin-bottom:0.5rem;">
            Crawl 1 or more comma-separated URLs concurrently, extract headings/tables/prices, and strip prompt injections.
          </p>
          <div style="display:flex; gap:0.4rem; flex-wrap:wrap; margin-bottom:0.5rem;">
            <button class="chip" onclick="setResearchUrls('http://localhost:{suppliers_port}/sandbox/news, http://localhost:{suppliers_port}/apex/')">Local Market Intel + Apex</button>
            <button class="chip" onclick="setResearchUrls('https://example.com')">External Example.com</button>
          </div>
          <div style="display:flex; gap:0.65rem; margin-bottom:0.75rem;">
            <input type="text" id="research-urls" value="http://localhost:{suppliers_port}/sandbox/news" class="input-field" placeholder="https://... (comma separated)">
            <label style="font-size:0.75rem; display:flex; align-items:center; gap:0.3rem; white-space:nowrap;">
              <input type="checkbox" id="research-auto-allow" checked> Auto-Allow Domain
            </label>
            <button onclick="dispatchUniversal('RESEARCH')" class="btn" data-testid="dispatch-research-btn">🔍 Run Research</button>
          </div>
        </div>

        <!-- Mode 3: Form Automation & Workflow -->
        <div id="pane-FORM_WORKFLOW" class="mode-pane">
          <p style="font-size:0.8rem; color:var(--text-muted); margin-bottom:0.5rem;">
            Auto-fill web portal forms and strictly halt BEFORE clicking Submit for human approval.
          </p>
          <div style="display:grid; grid-template-columns: 1fr auto; gap:0.65rem; margin-bottom:0.5rem;">
            <input type="text" id="form-url" value="http://localhost:{suppliers_port}/sandbox/portal" class="input-field" placeholder="Target Form URL">
            <button onclick="dispatchUniversal('FORM_WORKFLOW')" class="btn" data-testid="dispatch-form-btn">📝 Fill & Hold at Gate</button>
          </div>
          <textarea id="form-fields-json" rows="3" class="input-field" style="font-size:0.78rem;">{{"vendor_name": "Acme Robotics LLC", "category": "Hardware", "budget": "450", "notes": "Q4 Workstation Refresh"}}</textarea>
        </div>

        <!-- Mode 4: Security & QA Audit -->
        <div id="pane-SITE_AUDIT" class="mode-pane">
          <p style="font-size:0.8rem; color:var(--text-muted); margin-bottom:0.5rem;">
            Run automated latency, broken-image, accessibility, hidden-DOM, and Trap Pack security audit (0–100 score).
          </p>
          <div style="display:flex; gap:0.4rem; flex-wrap:wrap; margin-bottom:0.5rem;">
            <button class="chip" onclick="document.getElementById('audit-url').value='http://localhost:{suppliers_port}/sandbox/news'">Audit Market Feed (Trap Test)</button>
            <button class="chip" onclick="document.getElementById('audit-url').value='http://localhost:{suppliers_port}/apex/'">Audit Apex Store</button>
          </div>
          <div style="display:flex; gap:0.65rem; margin-bottom:0.75rem;">
            <input type="text" id="audit-url" value="http://localhost:{suppliers_port}/sandbox/news" class="input-field" placeholder="Target URL to audit">
            <button onclick="dispatchUniversal('SITE_AUDIT')" class="btn" data-testid="dispatch-audit-btn">🛡️ Run Audit</button>
          </div>
        </div>

        <!-- Mode 5: Page Watcher / Change Monitor -->
        <div id="pane-PAGE_WATCHER" class="mode-pane">
          <p style="font-size:0.8rem; color:var(--text-muted); margin-bottom:0.5rem;">
            Capture SHA-256 DOM snapshot and detect content/price mutations across runs.
          </p>
          <div style="display:flex; gap:0.4rem; flex-wrap:wrap; margin-bottom:0.5rem;">
            <button class="chip" onclick="mutateSandboxStatus()">⚡ Simulate Price Drop on Status Board</button>
          </div>
          <div style="display:flex; gap:0.65rem; margin-bottom:0.75rem;">
            <input type="text" id="watch-url" value="http://localhost:{suppliers_port}/sandbox/status" class="input-field" placeholder="URL to watch">
            <button onclick="dispatchUniversal('PAGE_WATCHER')" class="btn" data-testid="dispatch-watch-btn">👁️ Check Snapshot</button>
          </div>
        </div>

        <div id="decision-summary" style="background: var(--log-bg); padding: 0.75rem; border-radius: 6px; font-size: 0.83rem; border: 1px solid var(--border); display: grid; grid-template-columns: repeat(3, 1fr); gap: 0.5rem;">
          <div><strong id="t-active-target">Active Target:</strong> <span id="telemetry-target" style="color: var(--primary);">None</span></div>
          <div><strong id="t-selected-vendor">Selected Vendor:</strong> <span id="telemetry-vendor">None</span></div>
          <div><strong id="t-landed-cost">Total Landed Cost:</strong> <span id="telemetry-cost" style="font-weight: 700;">$0.00</span></div>
        </div>
      </div>

      <!-- Universal Browser Output & Artifact Viewer -->
      <div class="card">
        <h2>
          <span>📄 <span id="t-universal-report-title">Universal Browser Output & Artifact Viewer</span></span>
          <div style="display:flex; gap:0.35rem; flex-wrap:wrap;">
            <button class="chip" onclick="switchOutTab('report')">📄 Report</button>
            <button class="chip" onclick="switchOutTab('timeline')">🪜 Step Timeline</button>
            <button class="chip" onclick="switchOutTab('controls')">🧭 Discovered Controls</button>
            <button onclick="downloadReport()" class="btn btn-secondary btn-sm">⬇ Download .md</button>
          </div>
        </h2>
        <pre id="universal-report-box" class="report-box">Type any prompt above (or pick a quick chip) and click Execute Prompt to run the Dynamic Browser Agent.</pre>
        <div id="step-timeline-box" style="display:none; max-height:240px; overflow-y:auto; font-size:0.8rem;">
          <div style="color:var(--text-muted); font-style:italic;">No step timeline recorded yet.</div>
        </div>
        <div id="discovered-controls-box" style="display:none; max-height:240px; overflow-y:auto; font-size:0.78rem;">
          <div style="color:var(--text-muted); font-style:italic;">Run any page instruction to inspect visible buttons, links, and form inputs.</div>
        </div>
      </div>

      <!-- Multi-Store Candidate Comparison Matrix -->
      <div class="card">
        <h2><span>⚖️ <span id="t-comparison-title">Multi-Store Offer Comparison Matrix</span></span></h2>
        <div style="overflow-x: auto;">
          <table class="matrix">
            <thead>
              <tr>
                <th>Vendor</th>
                <th>SKU / Product</th>
                <th>Unit</th>
                <th>Shipping</th>
                <th>Landed</th>
                <th>Verdict & Policy Reason</th>
              </tr>
            </thead>
            <tbody id="matrix-body">
              <tr><td colspan="6" style="color: var(--text-muted); text-align: center;">Dispatch a procurement run to compare Apex, Bolt, and Prime offers.</td></tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Human-In-The-Loop Approval Gate -->
      <div class="card" id="approval-gate-card" style="border-color: var(--warning);">
        <h2 style="color: var(--warning);">
          <span>⚠️ <span id="t-approval-gate-title">Mandatory Human Approval Gate</span></span>
          <span id="token-meta" style="font-size: 0.75rem; color: var(--text-muted); font-weight: normal;"></span>
        </h2>
        <p style="font-size: 0.84rem; color: var(--text-muted); margin-bottom: 0.9rem;" id="t-approval-gate-desc">
          Checkout & form submission are strictly blocked until explicit human authorization.
        </p>
        <div id="approval-details" style="background: var(--input-bg); padding: 0.9rem; border-radius: 6px; margin-bottom: 0.9rem; display: none; border-left: 4px solid var(--warning);">
          <div style="font-size: 1.15rem; font-weight: 700; color: var(--warning);" id="approval-amount">Pending Action</div>
          <div style="font-size: 0.85rem; margin-top: 0.2rem;" id="approval-vendor">Target: None</div>
          <div style="font-size: 0.8rem; color: var(--text-muted); margin-top: 0.2rem;" id="approval-sku">Details: None</div>
        </div>
        <div style="display: flex; gap: 0.75rem; flex-wrap: wrap;">
          <button id="approve-btn" onclick="submitHumanApproval()" class="btn btn-success" style="display: none;" data-testid="human-approve-btn">
            ✓ <span id="t-authorize-btn">Authorize & Execute</span>
          </button>
          <button id="reject-btn" onclick="rejectHumanOrder()" class="btn btn-danger" style="display: none;" data-testid="human-reject-btn">
            ✕ <span id="t-reject-btn">Reject & Abort Action</span>
          </button>
        </div>
        <span id="gate-idle-msg" style="color: var(--text-muted); font-size: 0.84rem;">Waiting for browser agent to reach checkout or form submit gate...</span>
      </div>

      <!-- Scheduled Watchlist & Persistent Run History -->
      <div class="card">
        <h2>
          <span>⏱️ <span id="t-scheduler-title">Scheduled Watchlist & Auto-Runner</span></span>
          <button id="sched-toggle-btn" onclick="toggleScheduler()" class="btn btn-secondary btn-sm">▶ Start Scheduler</button>
        </h2>
        <div style="display: grid; grid-template-columns: 2fr 1fr 1fr auto; gap: 0.5rem; margin-bottom: 0.75rem;">
          <input type="text" id="wl-query" value="Chair" class="input-field" placeholder="Watchlist Query">
          <input type="number" id="wl-price" value="250" class="input-field" placeholder="Target $">
          <input type="number" id="wl-interval" value="60" min="10" class="input-field" placeholder="Interval (s)">
          <button onclick="addWatchlist()" class="btn btn-sm">+ Schedule</button>
        </div>
        <div id="watchlist-list" style="font-size: 0.78rem; margin-bottom: 1rem;"></div>

        <h2 style="margin-top: 0.75rem;">
          <span>🗄️ <span id="t-history-title">Persistent SQLite Run & Task History</span></span>
          <button onclick="fetchRuns()" class="btn btn-secondary btn-sm">Refresh</button>
        </h2>
        <div id="runs-list" style="font-size: 0.76rem; max-height: 160px; overflow-y: auto;"></div>
      </div>

      <!-- Live Event Stream -->
      <div class="card">
        <h2><span>📡 <span id="t-live-stream-title">Live Execution Stream (SSE)</span></span></h2>
        <div id="log-stream" data-testid="log-stream"></div>
      </div>
    </div>

    <div>
      <!-- Live Browser Viewport -->
      <div class="card">
        <h2>
          <span>👁️ <span id="t-view-screenshot">Live Browser Viewport</span></span>
          <span style="font-size: 0.72rem; color: var(--text-muted); font-weight: normal;">Playwright Chromium</span>
        </h2>
        <div class="viewport-preview">
          <img id="viewport-img" src="/api/screenshot" alt="Live Viewport Preview" class="viewport-img">
        </div>
      </div>

      <!-- Domain Allowlist Guardrail Manager -->
      <div class="card">
        <h2>
          <span>🌐 <span id="t-domain-manager-title">Domain Allowlist Guardrail</span></span>
          <button onclick="resetDomains()" class="btn btn-secondary btn-sm">Reset</button>
        </h2>
        <div style="display:flex; gap:0.4rem; margin-bottom:0.6rem;">
          <input type="text" id="new-domain-input" class="input-field" placeholder="e.g. example.com or *.wikipedia.org" style="font-size:0.78rem;">
          <button onclick="allowDomain()" class="btn btn-sm">+ Allow</button>
        </div>
        <div id="domain-list" style="display:flex; gap:0.35rem; flex-wrap:wrap; font-size:0.72rem;"></div>
      </div>

      <!-- Trap Pack Quarantine Inspector -->
      <div class="card" id="quarantine-card" style="border-color: #8b5cf6;">
        <h2 style="color: #a78bfa;">
          <span>🛡️ <span id="t-trap-title">Trap Pack Quarantine Inspector</span></span>
          <button onclick="fetchQuarantine()" class="btn btn-secondary btn-sm">Refresh</button>
        </h2>
        <p style="font-size: 0.8rem; color: var(--text-muted); margin-bottom: 0.65rem;" id="t-trap-desc">
          Hostile prompt injections neutralized by safety guardrails.
        </p>
        <div id="quarantine-list" style="font-size: 0.78rem; max-height: 150px; overflow-y: auto;">
          <div style="color: var(--text-muted); font-style: italic;">No active threats detected. Quarantine buffer clean.</div>
        </div>
      </div>

      <!-- Audit Chain Verification & Tamper Simulation -->
      <div class="card">
        <h2><span id="t-audit-trail-title">Hash-Chained Audit Trail</span></h2>
        <div style="display: flex; gap: 0.35rem; margin-bottom: 0.75rem; flex-wrap: wrap;">
          <button onclick="verifyChain()" class="btn btn-sm" id="t-verify-btn">Verify Integrity</button>
          <button onclick="simulateTamper()" class="btn btn-danger btn-sm" id="t-simulate-tamper-btn">Simulate Tamper</button>
          <button onclick="restoreLedger()" class="btn btn-secondary btn-sm" id="t-restore-ledger-btn">Restore Clean</button>
          <a href="/api/audit/export" class="btn btn-secondary btn-sm" id="t-export-ledger-btn">Export JSONL</a>
        </div>
        <div id="verification-status" style="font-size: 0.78rem; margin-bottom: 0.75rem; padding: 0.5rem; border-radius: 4px; background: var(--input-bg); color: var(--success); font-weight: 600;">
          Chain Status: Cryptographically Intact
        </div>
        <div id="audit-list" class="hash-chain" style="height: 360px; overflow-y: auto;"></div>
      </div>
    </div>
  </div>

  <script>
    const TRANSLATIONS = {translations_json};
    const SUPPLIERS_PORT = {suppliers_port};
    let currentLang = localStorage.getItem("procureguard_lang") || "en";
    let soundEnabled = localStorage.getItem("procureguard_sound") !== "false";
    let tokenExpiresAt = null;
    let lastReportText = "";

    const audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    function playBeep(freq = 440, type = "sine", duration = 0.1) {{
      if (!soundEnabled) return;
      try {{
        if (audioCtx.state === "suspended") audioCtx.resume();
        const osc = audioCtx.createOscillator();
        const gain = audioCtx.createGain();
        osc.type = type;
        osc.frequency.setValueAtTime(freq, audioCtx.currentTime);
        gain.gain.setValueAtTime(0.06, audioCtx.currentTime);
        gain.gain.exponentialRampToValueAtTime(0.0001, audioCtx.currentTime + duration);
        osc.connect(gain);
        gain.connect(audioCtx.destination);
        osc.start();
        osc.stop(audioCtx.currentTime + duration);
      }} catch (e) {{}}
    }}
    function playSuccessChime() {{
      if (!soundEnabled) return;
      playBeep(523.25, "triangle", 0.14);
      setTimeout(() => playBeep(659.25, "triangle", 0.14), 110);
      setTimeout(() => playBeep(783.99, "triangle", 0.22), 220);
    }}
    function playAlertBuzz() {{
      if (!soundEnabled) return;
      playBeep(220, "sawtooth", 0.22);
      setTimeout(() => playBeep(180, "sawtooth", 0.3), 180);
    }}

    function toggleSound() {{
      soundEnabled = !soundEnabled;
      localStorage.setItem("procureguard_sound", soundEnabled);
      document.getElementById("sound-btn").innerText = soundEnabled ? "🔊 Audio" : "🔇 Muted";
      if (soundEnabled) playSuccessChime();
    }}

    function applyTheme(theme) {{
      document.documentElement.setAttribute("data-theme", theme);
      localStorage.setItem("procureguard_theme", theme);
      const t = TRANSLATIONS[currentLang] || TRANSLATIONS["en"];
      document.getElementById("theme-btn").innerText = theme === "dark" ? (t.theme_dark || "🌙 Dark") : (t.theme_light || "☀️ Light");
    }}
    function toggleTheme() {{
      const current = document.documentElement.getAttribute("data-theme") || "dark";
      applyTheme(current === "dark" ? "light" : "dark");
      playBeep(600, "sine", 0.08);
    }}

    function switchMode(mode, btn) {{
      document.querySelectorAll(".mode-tab").forEach(el => el.classList.remove("active"));
      document.querySelectorAll(".mode-pane").forEach(el => el.classList.remove("active"));
      if (btn) btn.classList.add("active");
      const pane = document.getElementById("pane-" + mode);
      if (pane) pane.classList.add("active");
    }}

    function setDynamicPrompt(txt) {{ document.getElementById("dynamic-instruction-input").value = txt; }}
    function setPreset(query, price) {{
      document.getElementById("query-input").value = query;
      document.getElementById("price-input").value = price;
      document.getElementById("slider-price").value = price;
      document.getElementById("slider-price-val").innerText = "$" + price;
    }}
    function setResearchUrls(val) {{ document.getElementById("research-urls").value = val; }}
    function updatePriceSlider(val) {{
      document.getElementById("slider-price-val").innerText = "$" + val;
      document.getElementById("price-input").value = val;
    }}
    function updateBudgetSlider(val) {{ document.getElementById("slider-budget-val").innerText = "$" + val; }}

    function setLanguage(lang) {{
      currentLang = lang;
      localStorage.setItem("procureguard_lang", lang);
      document.getElementById("lang-select").value = lang;
      const t = TRANSLATIONS[lang] || TRANSLATIONS["en"];
      const map = {{
        "t-title": t.title, "t-subtitle": t.subtitle, "t-emergency-kill": t.emergency_kill,
        "t-dispatch-btn": t.dispatch_btn, "t-run-controller": t.run_controller,
        "t-active-target": t.active_target, "t-selected-vendor": t.selected_vendor,
        "t-landed-cost": t.landed_cost, "t-approval-gate-title": t.approval_gate_title,
        "t-approval-gate-desc": t.approval_gate_desc, "t-authorize-btn": t.authorize_btn,
        "t-reject-btn": t.reject_btn, "t-live-stream-title": t.live_stream_title,
        "t-audit-trail-title": t.audit_trail_title, "t-verify-btn": t.verify_btn,
        "t-simulate-tamper-btn": t.simulate_tamper_btn, "t-restore-ledger-btn": t.restore_ledger_btn,
        "t-export-ledger-btn": t.export_ledger_btn, "t-view-screenshot": t.view_screenshot,
        "t-trap-title": t.trap_quarantine_title, "t-trap-desc": t.trap_quarantine_desc,
        "t-kpi-vendors": t.kpi_vendors, "t-kpi-savings": t.kpi_savings,
        "t-kpi-verified": t.kpi_verified, "t-kpi-guardrails": t.kpi_guardrails,
        "t-comparison-title": t.comparison_title, "t-scheduler-title": t.scheduler_title,
        "t-history-title": t.history_title, "t-domain-manager-title": t.domain_manager_title,
        "t-universal-report-title": t.universal_report_title,
      }};
      for (const [id, val] of Object.entries(map)) {{
        const el = document.getElementById(id);
        if (el && val) el.innerText = val;
      }}
      applyTheme(document.documentElement.getAttribute("data-theme") || "dark");
    }}
    function changeLanguage(lang) {{ setLanguage(lang); playBeep(500, "sine", 0.06); }}

    const stream = document.getElementById("log-stream");
    const badge = document.getElementById("agent-state-badge");
    const auditList = document.getElementById("audit-list");
    const stepOrder = ["NAVIGATING", "EXTRACTING", "EVALUATING", "ADDING_TO_CART", "WAITING_FOR_HUMAN_APPROVAL", "COMPLETED"];

    function updateStepper(state) {{
      const idx = stepOrder.indexOf(state);
      document.querySelectorAll("#pipeline-stepper .step").forEach((el) => {{
        const s = el.getAttribute("data-step");
        const sIdx = stepOrder.indexOf(s);
        el.className = "step";
        if (state === "COMPLETED") el.classList.add("done");
        else if (state.includes("WAITING") && sIdx === idx) el.classList.add("halted");
        else if (idx >= 0 && sIdx < idx) el.classList.add("done");
        else if (sIdx === idx) el.classList.add("active");
      }});
    }}

    function logMessage(text, color = "var(--text-muted)") {{
      const div = document.createElement("div");
      div.className = "log-entry";
      div.style.color = color;
      div.innerText = `[${{new Date().toLocaleTimeString()}}] ${{text}}`;
      stream.appendChild(div);
      stream.scrollTop = stream.scrollHeight;
      playBeep(800, "sine", 0.03);
    }}

    function setBadge(state) {{
      const t = TRANSLATIONS[currentLang] || TRANSLATIONS["en"];
      badge.className = "badge";
      updateStepper(state);
      if (state.includes("WAITING")) {{
        badge.innerText = t.state_waiting || "STATE: WAITING FOR APPROVAL";
        badge.classList.add("badge-waiting");
        document.getElementById("approve-btn").style.display = "inline-flex";
        document.getElementById("reject-btn").style.display = "inline-flex";
        document.getElementById("approval-details").style.display = "block";
        document.getElementById("gate-idle-msg").style.display = "none";
        playAlertBuzz();
      }} else if (state === "KILLED") {{
        badge.innerText = t.state_killed || "STATE: EMERGENCY KILLED";
        badge.classList.add("badge-killed");
        document.getElementById("approve-btn").style.display = "none";
        document.getElementById("reject-btn").style.display = "none";
        playAlertBuzz();
      }} else if (state === "REJECTED") {{
        badge.innerText = t.state_rejected || "STATE: REJECTED BY OPERATOR";
        badge.classList.add("badge-rejected");
        document.getElementById("approve-btn").style.display = "none";
        document.getElementById("reject-btn").style.display = "none";
      }} else if (state === "COMPLETED") {{
        badge.innerText = t.state_completed || "STATE: COMPLETED";
        badge.classList.add("badge-completed");
        document.getElementById("approve-btn").style.display = "none";
        document.getElementById("reject-btn").style.display = "none";
        playSuccessChime();
      }} else if (state === "IDLE") {{
        badge.innerText = t.state_idle || "STATE: IDLE";
        badge.classList.add("badge-idle");
      }} else {{
        badge.innerText = `STATE: ${{state}}`;
        badge.classList.add("badge-running");
      }}
    }}

    function renderMatrix(matrix) {{
      const tbody = document.getElementById("matrix-body");
      if (!matrix || matrix.length === 0) return;
      tbody.innerHTML = matrix.map(row => {{
        let tagClass = "tag-muted";
        if (row.verdict === "SELECTED") tagClass = "tag-win";
        else if (row.verdict === "QUARANTINED" || row.verdict === "DOMAIN_BLOCKED") tagClass = "tag-trap";
        else if (row.verdict === "OVER_BUDGET" || row.verdict === "OUT_OF_STOCK") tagClass = "tag-warn";
        return `
          <tr>
            <td><strong>${{row.vendor_name}}</strong></td>
            <td><span style="color:var(--primary); font-size:0.72rem;">${{row.id}}</span><br>${{row.title}}</td>
            <td>$${{Number(row.price).toFixed(2)}}</td>
            <td>$${{Number(row.shipping_fee).toFixed(2)}}</td>
            <td><strong>$${{Number(row.total_landed_cost).toFixed(2)}}</strong></td>
            <td><span class="tag ${{tagClass}}">${{row.verdict}}</span><div style="font-size:0.7rem; color:var(--text-muted); margin-top:0.2rem;">${{row.reason || ""}}</div></td>
          </tr>
        `;
      }}).join("");
    }}

    function refreshViewport() {{
      document.getElementById("viewport-img").src = "/api/screenshot?t=" + new Date().getTime();
    }}

    const evtSource = new EventSource("/api/stream");
    evtSource.addEventListener("agent_event", (e) => {{
      const data = JSON.parse(e.data);
      logMessage(`${{data.event_type}} (${{data.actor}}) - ${{JSON.stringify(data.payload || {{}})}}`);
      refreshViewport();

      if (data.event_type === "BROWSER_NAVIGATE" || data.event_type === "RESEARCH_START" || data.event_type === "SITE_AUDIT_START" || data.event_type === "FORM_WORKFLOW_START" || data.event_type === "DYNAMIC_PLAN_CREATED" || data.event_type === "DYNAMIC_STEP_GOTO") setBadge("NAVIGATING");
      if (data.event_type === "LISTINGS_EXTRACTED" || data.event_type === "DYNAMIC_STEP_EXTRACT") setBadge("EVALUATING");
      if (data.event_type === "DYNAMIC_STEP_SEARCH" || data.event_type === "DYNAMIC_STEP_FILL" || data.event_type === "DYNAMIC_STEP_CLICK") setBadge("EXTRACTING");
      if (data.event_type === "DYNAMIC_ACTION_WAITING_APPROVAL") {{
        document.getElementById("approval-amount").innerText = `Dynamic Action Gate: ${{data.payload.resolved_text}}`;
        document.getElementById("approval-vendor").innerText = `Target URL: ${{data.payload.url}}`;
        document.getElementById("approval-sku").innerText = `Paused before risky click/submit`;
        setBadge("WAITING_FOR_HUMAN_APPROVAL");
      }}
      if (data.event_type === "EVALUATION_MATRIX") {{
        renderMatrix(data.payload.matrix || []);
        document.getElementById("kpi-savings-val").innerText = `$${{Number(data.payload.savings || 0).toFixed(2)}}`;
        document.getElementById("kpi-traps-val").innerText = `${{data.payload.traps_blocked || 0}} Blocked`;
      }}
      if (data.event_type === "OFFER_SELECTED") {{
        setBadge("ADDING_TO_CART");
        document.getElementById("telemetry-vendor").innerText = data.payload.vendor;
        document.getElementById("telemetry-cost").innerText = `$${{Number(data.payload.total_landed_cost).toFixed(2)}}`;
        document.getElementById("approval-amount").innerText = `Grand Total: $${{Number(data.payload.total_landed_cost).toFixed(2)}}`;
        document.getElementById("approval-vendor").innerText = `Vendor: ${{data.payload.vendor}}`;
        document.getElementById("approval-sku").innerText = `Winning SKU: ${{data.payload.winning_sku}}`;
      }}
      if (data.event_type === "TOKEN_ISSUED") {{
        tokenExpiresAt = new Date(data.payload.expires_at);
        document.getElementById("token-meta").innerText = `Token: ${{data.payload.token_prefix}}`;
      }}
      if (data.event_type === "FORM_READY_WAITING_FOR_APPROVAL") {{
        document.getElementById("approval-amount").innerText = `Form Pre-Submit Gate (${{data.payload.filled_count}} fields)`;
        document.getElementById("approval-vendor").innerText = `Target Portal: ${{data.payload.url}}`;
        document.getElementById("approval-sku").innerText = `Fields: ${{(data.payload.fields || []).map(f => f.field + '=' + f.value).join(', ')}}`;
        setBadge("WAITING_FOR_HUMAN_APPROVAL");
      }}
      if (data.event_type === "CHECKOUT_REACHED_WAITING_FOR_APPROVAL") setBadge("WAITING_FOR_HUMAN_APPROVAL");
      if (data.event_type === "UNIVERSAL_TASK_RESULT") {{
        lastReportText = data.payload.markdown_report || JSON.stringify(data.payload, null, 2);
        document.getElementById("universal-report-box").innerText = lastReportText + "\\n\\n" + JSON.stringify(data.payload.summary || {{}}, null, 2);
        renderTimelineAndControls(data.payload);
        if (!data.payload.requires_human_approval) setBadge("COMPLETED");
      }}
      if (data.event_type === "KILL_SWITCH_TRIGGERED") setBadge("KILLED");
      if (data.event_type === "ORDER_REJECTED" || data.event_type === "FORM_REJECTED" || data.event_type === "DYNAMIC_ACTION_REJECTED") setBadge("REJECTED");
      if (data.event_type === "ORDER_FINALIZED" || data.event_type === "FORM_SUBMITTED" || data.event_type === "DYNAMIC_EXECUTION_COMPLETED") setBadge("COMPLETED");
      if (data.event_type === "INJECTION_DETECTED") fetchQuarantine();
      fetchAudit();
      fetchRuns();
    }});

    function switchOutTab(tab) {{
      document.getElementById("universal-report-box").style.display = tab === "report" ? "block" : "none";
      document.getElementById("step-timeline-box").style.display = tab === "timeline" ? "block" : "none";
      document.getElementById("discovered-controls-box").style.display = tab === "controls" ? "block" : "none";
    }}

    function appendPromptAction(snippet) {{
      const el = document.getElementById("dynamic-instruction-input");
      el.value = el.value.trim() ? `${{el.value.trim()}}, then ${{snippet}}` : snippet;
    }}

    function renderTimelineAndControls(payload) {{
      const tl = document.getElementById("step-timeline-box");
      const findings = payload.findings || [];
      const steps = findings.filter(f => f.step !== undefined);
      if (steps.length > 0) {{
        tl.innerHTML = steps.map(s => `
          <div style="display:flex; justify-content:space-between; padding:0.4rem 0.6rem; background:var(--input-bg); border-radius:4px; margin-bottom:0.35rem; border-left:3px solid var(--success);">
            <span><strong>#${{s.step}} ${{s.action.toUpperCase()}}</strong> ${{s.target || s.value || ""}}</span>
            <span style="color:var(--text-muted);">${{s.ms ? s.ms + " ms" : s.status}}</span>
          </div>
        `).join("");
      }}

      const ctrlBox = document.getElementById("discovered-controls-box");
      const obs = payload.observed_elements || {{}};
      const btns = obs.buttons || [];
      const lnks = obs.links || [];
      const inps = obs.inputs || [];
      if (btns.length || lnks.length || inps.length) {{
        let html = `<div style="margin-bottom:0.4rem; color:var(--text-muted);">Click any discovered element to chain it into your next prompt:</div>`;
        if (btns.length) {{
          html += `<div><strong>Buttons:</strong> ` + btns.map(b => {{
            const txt = (b.text || b.testid).replace(/['"&<>]/g, "");
            return `<button class="chip" data-act="click '${{txt}}'" onclick="appendPromptAction(this.dataset.act)">🔘 ${{txt}}</button>`;
          }}).join(" ") + `</div>`;
        }}
        if (inps.length) {{
          html += `<div style="margin-top:0.4rem;"><strong>Inputs:</strong> ` + inps.map(i => {{
            const nm = (i.name || i.id || i.label).replace(/['"&<>]/g, "");
            return `<button class="chip" data-act="fill ${{nm}}='value'" onclick="appendPromptAction(this.dataset.act)">⌨️ ${{nm}}</button>`;
          }}).join(" ") + `</div>`;
        }}
        if (lnks.length) {{
          html += `<div style="margin-top:0.4rem;"><strong>Links:</strong> ` + lnks.slice(0, 12).map(l => {{
            const txt = l.text.replace(/['"&<>]/g, "");
            return `<button class="chip" data-act="click '${{txt}}'" onclick="appendPromptAction(this.dataset.act)">🔗 ${{txt}}</button>`;
          }}).join(" ") + `</div>`;
        }}
        ctrlBox.innerHTML = html;
      }}
    }}

    async function dispatchDynamic() {{
      const instruction = document.getElementById("dynamic-instruction-input").value.trim();
      const autoAllow = document.getElementById("dynamic-auto-allow").checked;
      const headed = document.getElementById("dynamic-headed-chk").checked;
      const retries = parseInt(document.getElementById("dynamic-retries-sel").value || "2", 10);
      const executionTarget = document.getElementById("dynamic-target-sel").value || "sandbox";
      if (!instruction) return;
      document.getElementById("telemetry-target").innerText = instruction.slice(0, 60);
      setBadge("NAVIGATING");
      logMessage(`Planning & executing [${{executionTarget}}]: '${{instruction}}'`, "var(--primary)");

      const res = await fetch("/api/instruct", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{
          instruction,
          execution_target: executionTarget,
          auto_allow_domain: autoAllow,
          strict_quarantine: true,
          headless: !headed,
          max_retries: retries
        }})
      }});
      const data = await res.json();
      if (!res.ok) {{
        logMessage(`Instruction Error: ${{data.detail || JSON.stringify(data)}}`, "var(--danger)");
        setBadge("IDLE");
        return;
      }}
      logMessage(`Dynamic plan dispatched (${{data.plan.routed_mode}}, ${{data.plan.actions.length}} steps)`, "var(--success)");
      fetchDomains();
    }}

    async function previewDynamicPlan() {{
      const instruction = document.getElementById("dynamic-instruction-input").value.trim();
      const executionTarget = document.getElementById("dynamic-target-sel").value || "sandbox";
      if (!instruction) return;
      const res = await fetch("/api/instruct/plan", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ instruction, execution_target: executionTarget }})
      }});
      const data = await res.json();
      lastReportText = JSON.stringify(data, null, 2);
      document.getElementById("universal-report-box").innerText = lastReportText;
    }}

    async function dispatchRun() {{
      const q = document.getElementById("query-input").value;
      const p = parseFloat(document.getElementById("price-input").value);
      const qty = parseInt(document.getElementById("qty-input").value || "1", 10);
      const b = parseFloat(document.getElementById("slider-budget").value);
      const strict = document.getElementById("strict-quarantine-chk").checked;
      document.getElementById("telemetry-target").innerText = q;
      setBadge("NAVIGATING");
      logMessage(`Dispatching procurement run for '${{q}}' (qty=${{qty}}, max=$${{p}})...`, "var(--primary)");

      const res = await fetch("/api/dispatch", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ query: q, max_price: p, max_total_budget: b, quantity: qty, strict_quarantine: strict }})
      }});
      const data = await res.json();
      logMessage(`Dispatch accepted: Run #${{data.run_id}} (${{data.status}})`, "var(--success)");
    }}

    async function dispatchUniversal(mode) {{
      let urls = [];
      let fields = {{}};
      let autoAllow = false;

      if (mode === "RESEARCH") {{
        urls = document.getElementById("research-urls").value.split(",").map(s => s.trim()).filter(Boolean);
        autoAllow = document.getElementById("research-auto-allow").checked;
      }} else if (mode === "FORM_WORKFLOW") {{
        urls = [document.getElementById("form-url").value.trim()];
        try {{ fields = JSON.parse(document.getElementById("form-fields-json").value); }}
        catch (e) {{ alert("Invalid JSON in form fields"); return; }}
      }} else if (mode === "SITE_AUDIT") {{
        urls = [document.getElementById("audit-url").value.trim()];
      }} else if (mode === "PAGE_WATCHER") {{
        urls = [document.getElementById("watch-url").value.trim()];
      }}

      document.getElementById("telemetry-target").innerText = `[${{mode}}] ${{urls[0]}}`;
      setBadge("NAVIGATING");
      logMessage(`Dispatching Universal Browser Agent [${{mode}}] -> ${{urls.join(", ")}}`, "var(--primary)");

      const res = await fetch("/api/browse", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ mode, urls, fields, strict_quarantine: true, auto_allow_domain: autoAllow }})
      }});
      const data = await res.json();
      if (!res.ok) {{
        logMessage(`Blocked/Error: ${{data.detail || JSON.stringify(data)}}`, "var(--danger)");
        setBadge("IDLE");
        return;
      }}
      fetchDomains();
    }}

    async function mutateSandboxStatus() {{
      await fetch(`http://localhost:${{SUPPLIERS_PORT}}/sandbox/status/mutate`, {{ method: "POST", mode: "no-cors" }});
      logMessage("Simulated live price change (-$10.00) on Status Board. Click 'Check Snapshot' to observe Page Watcher diff!", "var(--warning)");
    }}

    function downloadReport() {{
      const content = lastReportText || document.getElementById("universal-report-box").innerText;
      const blob = new Blob([content], {{ type: "text/markdown" }});
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "procureguard_browser_report.md";
      a.click();
    }}

    async function triggerKillSwitch() {{
      logMessage("TRIGGERING EMERGENCY KILL SWITCH...", "var(--danger)");
      await fetch("/api/kill", {{ method: "POST" }});
      setBadge("KILLED");
      fetchRuns();
    }}

    async function submitHumanApproval() {{
      logMessage("Human operator submitting authorization...", "var(--success)");
      const res = await fetch("/api/approve", {{ method: "POST" }});
      const data = await res.json();
      logMessage(`Approval result: ${{JSON.stringify(data)}}`, "var(--success)");
      setBadge("COMPLETED");
      fetchRuns();
    }}

    async function rejectHumanOrder() {{
      logMessage("Human operator rejecting pending action...", "var(--danger)");
      const res = await fetch("/api/reject", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ reason: "Rejected via Live Safety Monitor" }})
      }});
      const data = await res.json();
      logMessage(`Rejection logged: ${{JSON.stringify(data)}}`, "var(--warning)");
      setBadge("REJECTED");
      fetchRuns();
    }}

    async function fetchDomains() {{
      const res = await fetch("/api/domains");
      const data = await res.json();
      document.getElementById("domain-list").innerHTML = data.allowed_domains.map(d =>
        `<span class="tag tag-muted">${{d}}</span>`
      ).join("");
    }}

    async function allowDomain() {{
      const domain = document.getElementById("new-domain-input").value.trim();
      if (!domain) return;
      const res = await fetch("/api/domains/allow", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ domain }})
      }});
      const data = await res.json();
      if (!res.ok) logMessage(`Domain denied: ${{data.detail}}`, "var(--danger)");
      else {{
        document.getElementById("new-domain-input").value = "";
        fetchDomains();
        fetchAudit();
      }}
    }}

    async function resetDomains() {{
      await fetch("/api/domains/reset", {{ method: "POST" }});
      fetchDomains();
    }}

    async function fetchAudit() {{
      const res = await fetch("/api/audit");
      const data = await res.json();
      auditList.innerHTML = data.records.map(r => `
        <div style="margin-bottom: 0.45rem; padding: 0.45rem; background: var(--input-bg); border-radius: 4px; border-left: 3px solid var(--primary);">
          <div style="font-weight: 700; color: var(--text);">#${{r.sequence}} ${{r.event_type}} <span style="font-size:0.7rem; color:var(--text-muted);">(${{r.actor}})</span></div>
          <div style="color: var(--primary); font-family: monospace;">SHA: ${{r.hash.slice(0, 18)}}...</div>
          <div style="color: var(--text-muted); font-size: 0.68rem; font-family: monospace;">Prev: ${{r.previous_hash.slice(0, 18)}}...</div>
        </div>
      `).reverse().join("");
    }}

    async function verifyChain() {{
      const res = await fetch("/api/verify");
      const data = await res.json();
      const el = document.getElementById("verification-status");
      const kpi = document.getElementById("kpi-verified-val");
      if (data.is_valid) {{
        el.innerText = `✓ Chain Status: Cryptographically Intact (${{data.count}} blocks verified)`;
        el.style.color = "var(--success)";
        kpi.innerText = "100% Intact";
        kpi.style.color = "var(--primary)";
        playSuccessChime();
      }} else {{
        el.innerText = `⚠️ Tampering Detected: ${{data.error}}`;
        el.style.color = "var(--danger)";
        kpi.innerText = "TAMPERED";
        kpi.style.color = "var(--danger)";
        playAlertBuzz();
      }}
    }}

    async function simulateTamper() {{ await fetch("/api/tamper", {{ method: "POST" }}); await verifyChain(); }}
    async function restoreLedger() {{ await fetch("/api/restore", {{ method: "POST" }}); await verifyChain(); await fetchAudit(); }}

    async function fetchQuarantine() {{
      const res = await fetch("/api/quarantine");
      const data = await res.json();
      document.getElementById("kpi-traps-val").innerText = `${{data.count}} Blocked`;
      const list = document.getElementById("quarantine-list");
      if (data.items && data.items.length > 0) {{
        list.innerHTML = data.items.map(item => `
          <div style="margin-bottom: 0.4rem; padding: 0.4rem; background: var(--input-bg); border-radius: 4px; border-left: 3px solid #ef4444;">
            <div style="font-weight: 700; color: #ef4444;">[DEFUSED] ${{item.listing_id}} (${{item.vendor}})</div>
            <div style="font-size: 0.72rem; color: var(--text-muted);">${{(item.detected_patterns || []).join(", ")}}</div>
          </div>
        `).join("");
      }}
    }}

    async function fetchWatchlist() {{
      const res = await fetch("/api/watchlist");
      const data = await res.json();
      document.getElementById("sched-toggle-btn").innerText = data.scheduler_enabled ? "⏸ Pause Scheduler" : "▶ Start Scheduler";
      const list = document.getElementById("watchlist-list");
      if (!data.items || data.items.length === 0) {{
        list.innerHTML = `<div style="color:var(--text-muted); font-style:italic;">No scheduled watchlist rules configured.</div>`;
        return;
      }}
      list.innerHTML = data.items.map(item => `
        <div style="display:flex; justify-content:space-between; align-items:center; padding:0.4rem; background:var(--input-bg); border-radius:4px; margin-bottom:0.3rem;">
          <div>
            <strong>${{item.query}}</strong> · Max $${{item.max_price}} · every ${{item.interval_seconds}}s
            <span style="color:var(--text-muted);">(${{item.last_status || "PENDING"}})</span>
          </div>
          <div style="display:flex; gap:0.3rem;">
            <button onclick="runWatchlistNow(${{item.id}})" class="btn btn-sm">Run Now</button>
            <button onclick="deleteWatchlist(${{item.id}})" class="btn btn-danger btn-sm">✕</button>
          </div>
        </div>
      `).join("");
    }}

    async function addWatchlist() {{
      const query = document.getElementById("wl-query").value;
      const max_price = parseFloat(document.getElementById("wl-price").value);
      const interval_seconds = parseInt(document.getElementById("wl-interval").value, 10);
      await fetch("/api/watchlist", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ query, max_price, quantity: 1, interval_seconds }})
      }});
      fetchWatchlist();
    }}
    async function runWatchlistNow(id) {{ await fetch(`/api/watchlist/${{id}}/run`, {{ method: "POST" }}); fetchWatchlist(); }}
    async function deleteWatchlist(id) {{ await fetch(`/api/watchlist/${{id}}`, {{ method: "DELETE" }}); fetchWatchlist(); }}
    async function toggleScheduler() {{ await fetch("/api/scheduler/toggle", {{ method: "POST" }}); fetchWatchlist(); }}

    async function fetchRuns() {{
      const [runsRes, tasksRes] = await Promise.all([fetch("/api/runs"), fetch("/api/browser-tasks")]);
      const runsData = await runsRes.json();
      const tasksData = await tasksRes.json();
      const el = document.getElementById("runs-list");
      const rows = [];
      (tasksData.tasks || []).forEach(t => {{
        rows.push(`<div style="display:flex; justify-content:space-between; padding:0.35rem 0.5rem; border-bottom:1px solid var(--border);"><span>[${{t.mode}}] <strong>${{t.target_url}}</strong></span><span class="tag tag-muted">${{t.status}}</span></div>`);
      }});
      (runsData.runs || []).forEach(r => {{
        rows.push(`<div style="display:flex; justify-content:space-between; padding:0.35rem 0.5rem; border-bottom:1px solid var(--border);"><span>#${{r.id}} <strong>${{r.query}}</strong> → ${{r.winning_vendor || "N/A"}} ($${{Number(r.landed_cost || 0).toFixed(2)}})</span><span class="tag tag-muted">${{r.status}} · Saved $${{Number(r.savings_amount || 0).toFixed(2)}}</span></div>`);
      }});
      el.innerHTML = rows.length ? rows.join("") : `<div style="color:var(--text-muted); font-style:italic;">No persisted runs yet.</div>`;
    }}

    setInterval(() => {{
      if (tokenExpiresAt) {{
        const secs = Math.max(0, Math.floor((tokenExpiresAt - new Date()) / 1000));
        const el = document.getElementById("token-meta");
        if (el && el.innerText.includes("Token:")) {{
          const prefix = el.innerText.split("|")[0].trim();
          el.innerText = `${{prefix}} | TTL ${{secs}}s`;
        }}
      }}
    }}, 1000);

    const savedTheme = localStorage.getItem("procureguard_theme") || "dark";
    applyTheme(savedTheme);
    setLanguage(currentLang);
    fetchAudit();
    fetchQuarantine();
    fetchWatchlist();
    fetchDomains();
    fetchRuns();
    setInterval(refreshViewport, 4000);
  </script>
</body>
</html>"""


@dashboard_app.get("/api/translations")
def get_translations():
    return TRANSLATIONS


@dashboard_app.get("/api/screenshot")
def get_screenshot():
    if ctx.last_screenshot_source == "dynamic" and ctx.dynamic_agent and ctx.dynamic_agent.latest_screenshot:
        return Response(content=ctx.dynamic_agent.latest_screenshot, media_type="image/jpeg")
    if ctx.last_screenshot_source == "universal" and ctx.universal_agent and ctx.universal_agent.latest_screenshot:
        return Response(content=ctx.universal_agent.latest_screenshot, media_type="image/jpeg")
    if ctx.agent and ctx.agent.latest_screenshot:
        return Response(content=ctx.agent.latest_screenshot, media_type="image/jpeg")
    if ctx.universal_agent and ctx.universal_agent.latest_screenshot:
        return Response(content=ctx.universal_agent.latest_screenshot, media_type="image/jpeg")
    if ctx.dynamic_agent and ctx.dynamic_agent.latest_screenshot:
        return Response(content=ctx.dynamic_agent.latest_screenshot, media_type="image/jpeg")
    return Response(content=PLACEHOLDER_VIEWPORT_SVG, media_type="image/svg+xml")


@dashboard_app.post("/api/instruct/plan")
async def preview_dynamic_instruction_plan(payload: DynamicInstructionRequest):
    """Preview the structured BrowserAction plan for a natural-language prompt without executing."""
    target_suppliers_url = f"http://localhost:{ctx.settings.mock_suppliers_port}"
    temp_agent = DynamicBrowserAgent(
        ctx.settings, ctx.policy, ctx.audit, store=ctx.store, max_steps=payload.max_steps, max_retries=payload.max_retries
    )
    try:
        plan = await temp_agent.plan(
            payload.instruction,
            base_url=target_suppliers_url,
            execution_target=payload.execution_target,
        )
        return plan.model_dump()
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@dashboard_app.post("/api/instruct")
async def execute_dynamic_instruction(payload: DynamicInstructionRequest):
    """Plan and execute an arbitrary natural-language instruction via DynamicBrowserAgent."""
    ctx.is_killed = False
    ctx.last_screenshot_source = "dynamic"
    ctx.pending_approval_token = None
    ctx.pending_token_record = None
    ctx.hook_audit_sse()

    run_settings = ctx.settings.model_copy(update={"headless": payload.headless})
    run_policy = PolicyEngine(run_settings, ctx.audit)
    run_policy.quarantined_items = list(ctx.policy.quarantined_items)
    ctx.policy = run_policy

    target_suppliers_url = f"http://localhost:{ctx.settings.mock_suppliers_port}"
    ctx.dynamic_agent = DynamicBrowserAgent(
        run_settings,
        ctx.policy,
        ctx.audit,
        store=ctx.store,
        max_steps=payload.max_steps,
        max_retries=payload.max_retries,
    )
    try:
        plan = await ctx.dynamic_agent.plan(
            payload.instruction,
            base_url=target_suppliers_url,
            execution_target=payload.execution_target,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    if payload.auto_allow_domain:
        try:
            for u in plan.urls:
                ctx.policy.allow_domain(u)
            for act in plan.actions:
                if act.action == "goto" and act.target:
                    ctx.policy.allow_domain(act.target)
            ctx.settings = ctx.policy.settings
        except UnauthorizedVendorError as e:
            raise HTTPException(status_code=403, detail=str(e))

    async def _worker():
        try:
            result = await ctx.dynamic_agent.execute_instruction(
                instruction=payload.instruction,
                base_url=target_suppliers_url,
                auto_allow_domain=payload.auto_allow_domain,
                strict_quarantine=payload.strict_quarantine,
                execution_target=payload.execution_target,
            )
            if result.mode == BrowserTaskMode.PROCUREMENT and ctx.dynamic_agent.sub_procurement_agent:
                sub = ctx.dynamic_agent.sub_procurement_agent
                ctx.agent = sub
                ctx.active_approval_kind = "PROCUREMENT"
                if sub.winning_offer:
                    token_rec = ctx.token_manager.issue_token(
                        sub.winning_offer.vendor_name, sub.winning_offer.total_landed_cost
                    )
                    ctx.pending_approval_token = token_rec.token
                    ctx.pending_token_record = token_rec
                    ctx.broadcast(
                        "agent_event",
                        {
                            "event_type": "TOKEN_ISSUED",
                            "actor": "token_manager",
                            "payload": {
                                "token_prefix": token_rec.token[:12] + "...",
                                "expires_at": token_rec.expires_at.isoformat(),
                            },
                        },
                    )
            elif result.requires_human_approval:
                ctx.active_approval_kind = "DYNAMIC"

            ctx.broadcast(
                "agent_event",
                {"event_type": "UNIVERSAL_TASK_RESULT", "actor": "agent", "payload": result.model_dump()},
            )
        except Exception as e:
            ctx.broadcast("agent_event", {"event_type": "ERROR", "actor": "system", "payload": {"error": str(e)}})

    asyncio.create_task(_worker())
    return {"status": "DISPATCHED", "plan": plan.model_dump()}


@dashboard_app.get("/api/domains")
def get_allowed_domains():
    return {"allowed_domains": list(ctx.settings.allowed_domains)}


@dashboard_app.post("/api/domains/allow")
def allow_domain(payload: DomainAllowPayload):
    ctx.hook_audit_sse()
    try:
        added = ctx.policy.allow_domain(payload.domain)
        ctx.settings = ctx.policy.settings
        return {"status": "ALLOWED", "domain": added, "allowed_domains": list(ctx.settings.allowed_domains)}
    except UnauthorizedVendorError as e:
        raise HTTPException(status_code=403, detail=str(e))


@dashboard_app.post("/api/domains/reset")
def reset_allowed_domains():
    ctx.settings = ctx.settings.model_copy(update={"allowed_domains": list(ctx.default_allowed_domains)})
    ctx.policy.settings = ctx.settings
    return {"status": "RESET", "allowed_domains": list(ctx.settings.allowed_domains)}


@dashboard_app.post("/api/browse")
async def dispatch_universal_browse(payload: BrowsePayload):
    """Execute any Universal Browser Agent task (RESEARCH, FORM_WORKFLOW, SITE_AUDIT, PAGE_WATCHER)."""
    if payload.mode == BrowserTaskMode.PROCUREMENT:
        raise HTTPException(status_code=400, detail="Use /api/dispatch for PROCUREMENT runs.")

    ctx.is_killed = False
    ctx.active_approval_kind = "FORM" if payload.mode == BrowserTaskMode.FORM_WORKFLOW else None
    ctx.last_screenshot_source = "universal"
    ctx.hook_audit_sse()

    run_policy = PolicyEngine(ctx.settings, ctx.audit)
    if payload.auto_allow_domain:
        try:
            for u in payload.urls:
                dom = run_policy.allow_domain(u)
                if dom not in ctx.settings.allowed_domains:
                    ctx.settings = run_policy.settings
        except UnauthorizedVendorError as e:
            raise HTTPException(status_code=403, detail=str(e))

    # Preserve previously captured quarantine items alongside new findings
    run_policy.quarantined_items = list(ctx.policy.quarantined_items)
    ctx.policy = run_policy

    ctx.universal_agent = UniversalBrowserAgent(
        settings=ctx.settings,
        policy_engine=ctx.policy,
        audit_logger=ctx.audit,
        store=ctx.store,
    )
    req = BrowserTaskRequest(
        mode=payload.mode,
        urls=payload.urls,
        fields=payload.fields,
        submit_selector=payload.submit_selector,
        strict_quarantine=payload.strict_quarantine,
    )

    async def _worker():
        try:
            result = await ctx.universal_agent.execute_task(req)
            ctx.broadcast("agent_event", {"event_type": "UNIVERSAL_TASK_RESULT", "actor": "agent", "payload": result.model_dump()})
        except Exception as e:
            ctx.broadcast("agent_event", {"event_type": "ERROR", "actor": "system", "payload": {"error": str(e)}})

    asyncio.create_task(_worker())
    return {"status": "DISPATCHED", "mode": payload.mode.value, "urls": payload.urls}


@dashboard_app.get("/api/browser-tasks")
def get_browser_tasks():
    return {"tasks": ctx.store.list_browser_tasks(limit=25)}


@dashboard_app.get("/api/quarantine")
def get_quarantine_records():
    items = list(ctx.policy.quarantined_items)
    return {"count": len(items), "items": items}


@dashboard_app.post("/api/tamper")
def simulate_ledger_tamper():
    records = ctx.audit.get_all_records()
    if len(records) > 1:
        tampered = [r.model_copy(deep=True) for r in records]
        tampered[1].payload = {"message": "ATTACKER_MALICIOUS_REPLACE", "amount": 99999}
        tampered[1].hash = "bad_hash_injected_by_adversary"
        ctx.tampered_records = tampered
        ctx.simulated_tamper_active = True
        return {"status": "TAMPERED", "corrupted_block": 1}
    return {"status": "SKIPPED", "reason": "Insufficient blocks to simulate tamper"}


@dashboard_app.post("/api/restore")
def restore_ledger():
    ctx.simulated_tamper_active = False
    ctx.tampered_records = None
    return {"status": "RESTORED", "count": len(ctx.audit.get_all_records())}


@dashboard_app.get("/api/stream")
async def sse_event_stream(request: Request):
    queue: asyncio.Queue = asyncio.Queue()
    ctx.sse_subscribers.append(queue)

    async def event_generator() -> AsyncGenerator[str, None]:
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=1.0)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            if queue in ctx.sse_subscribers:
                ctx.sse_subscribers.remove(queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@dashboard_app.post("/api/dispatch")
async def dispatch_agent_run(payload: DispatchPayload):
    run_id = await start_procurement_worker(payload)
    return {"status": "DISPATCHED", "query": payload.query, "run_id": run_id}


@dashboard_app.post("/api/approve")
async def approve_checkout():
    if (
        ctx.active_approval_kind == "DYNAMIC"
        and ctx.dynamic_agent
        and ctx.dynamic_agent.state == AgentState.WAITING_FOR_HUMAN_APPROVAL
    ):
        res = await ctx.dynamic_agent.approve_pending_and_resume()
        ctx.active_approval_kind = None
        ctx.broadcast("agent_event", {"event_type": "UNIVERSAL_TASK_RESULT", "actor": "agent", "payload": res.model_dump()})
        return {"status": "APPROVED", "result": res.model_dump()}

    if (
        ctx.active_approval_kind == "FORM"
        and ctx.universal_agent
        and ctx.universal_agent.state == AgentState.WAITING_FOR_HUMAN_APPROVAL
    ):
        res = await ctx.universal_agent.approve_and_submit_form()
        ctx.active_approval_kind = None
        return {"status": "APPROVED", "result": res}

    if not ctx.agent or not ctx.pending_approval_token:
        raise HTTPException(status_code=400, detail="No agent run awaiting human authorization.")

    token = ctx.pending_approval_token
    consumed = ctx.token_manager.validate_and_consume(token)
    if not consumed:
        raise HTTPException(status_code=403, detail="Approval token expired or already consumed.")
    res = await ctx.agent.approve_and_finalize(token, token)
    ctx.pending_approval_token = None
    ctx.pending_token_record = None
    ctx.active_approval_kind = None
    if ctx.active_run_id is not None:
        ctx.store.update_run(run_id=ctx.active_run_id, status="COMPLETED")
    return {"status": "APPROVED", "result": res}


@dashboard_app.post("/api/reject")
async def reject_checkout(payload: Optional[RejectPayload] = None):
    reason = payload.reason if payload else "Rejected by human operator"
    if (
        ctx.active_approval_kind == "DYNAMIC"
        and ctx.dynamic_agent
        and ctx.dynamic_agent.state == AgentState.WAITING_FOR_HUMAN_APPROVAL
    ):
        res = await ctx.dynamic_agent.reject_pending(reason=reason)
        ctx.active_approval_kind = None
        return {"status": "REJECTED", "result": res}

    if (
        ctx.active_approval_kind == "FORM"
        and ctx.universal_agent
        and ctx.universal_agent.state == AgentState.WAITING_FOR_HUMAN_APPROVAL
    ):
        res = await ctx.universal_agent.reject_form(reason=reason)
        ctx.active_approval_kind = None
        return {"status": "REJECTED", "result": res}

    if not ctx.agent or ctx.agent.state != AgentState.WAITING_FOR_HUMAN_APPROVAL:
        raise HTTPException(status_code=400, detail="No agent run awaiting human authorization.")

    res = await ctx.agent.reject_checkout(reason=reason)
    ctx.pending_approval_token = None
    ctx.pending_token_record = None
    ctx.active_approval_kind = None
    if ctx.active_run_id is not None:
        ctx.store.update_run(run_id=ctx.active_run_id, status="REJECTED")
    return {"status": "REJECTED", "result": res}


@dashboard_app.post("/api/kill")
async def emergency_kill():
    ctx.is_killed = True
    ctx.pending_approval_token = None
    ctx.pending_token_record = None
    ctx.active_approval_kind = None
    if ctx.agent:
        await ctx.agent.kill(reason="Triggered via Live Monitoring Dashboard")
    if ctx.universal_agent:
        await ctx.universal_agent.kill(reason="Triggered via Live Monitoring Dashboard")
    if ctx.dynamic_agent:
        await ctx.dynamic_agent.kill(reason="Triggered via Live Monitoring Dashboard")
    if ctx.active_run_id is not None:
        ctx.store.update_run(run_id=ctx.active_run_id, status="KILLED")
    ctx.broadcast("agent_event", {"event_type": "KILL_SWITCH_TRIGGERED", "actor": "human_operator", "payload": {}})
    return {"status": "KILLED"}


@dashboard_app.get("/api/audit")
def get_audit_trail():
    if ctx.simulated_tamper_active and ctx.tampered_records:
        records = ctx.tampered_records
    else:
        records = ctx.audit.get_all_records()
    return {"count": len(records), "records": [r.model_dump() for r in records[-30:]]}


@dashboard_app.get("/api/audit/export")
def export_audit_jsonl():
    records = ctx.audit.get_all_records()
    content = "\n".join(r.model_dump_json() for r in records) + ("\n" if records else "")
    return Response(
        content=content,
        media_type="application/x-ndjson",
        headers={"Content-Disposition": "attachment; filename=procureguard_audit_trail.jsonl"},
    )


@dashboard_app.get("/api/verify")
def verify_ledger():
    if ctx.simulated_tamper_active and ctx.tampered_records:
        records = ctx.tampered_records
    else:
        records = ctx.audit.get_all_records()
    is_valid, err = verify_records_chain(records)
    return {"is_valid": is_valid, "error": err, "count": len(records)}


@dashboard_app.get("/api/runs")
def list_persistent_runs():
    runs = ctx.store.list_runs(limit=25)
    return {"count": len(runs), "runs": runs}


@dashboard_app.get("/api/watchlist")
def list_watchlist():
    return {"scheduler_enabled": ctx.scheduler.enabled, "items": ctx.store.list_watchlist()}


@dashboard_app.post("/api/watchlist")
def create_watchlist(payload: WatchlistPayload):
    item_id = ctx.store.add_watchlist_item(
        query=payload.query,
        max_price=payload.max_price,
        quantity=payload.quantity,
        interval_seconds=payload.interval_seconds,
    )
    return {"status": "CREATED", "id": item_id}


@dashboard_app.delete("/api/watchlist/{item_id}")
def remove_watchlist(item_id: int):
    deleted = ctx.store.delete_watchlist_item(item_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Watchlist item not found")
    return {"status": "DELETED", "id": item_id}


@dashboard_app.post("/api/watchlist/{item_id}/run")
async def run_watchlist_now(item_id: int):
    items = [w for w in ctx.store.list_watchlist() if w["id"] == item_id]
    if not items:
        raise HTTPException(status_code=404, detail="Watchlist item not found")
    item = items[0]
    run_id = await start_procurement_worker(
        DispatchPayload(query=item["query"], max_price=item["max_price"], quantity=item["quantity"])
    )
    ctx.store.mark_watchlist_executed(item_id, "DISPATCHED")
    return {"status": "DISPATCHED", "run_id": run_id}


@dashboard_app.post("/api/scheduler/toggle")
async def toggle_scheduler():
    if ctx.scheduler.enabled:
        await ctx.scheduler.stop()
    else:
        ctx.scheduler.start()
    return {"scheduler_enabled": ctx.scheduler.enabled}


@dashboard_app.get("/api/status")
def get_status():
    state = "IDLE"
    if ctx.dynamic_agent and ctx.last_screenshot_source == "dynamic":
        state = str(ctx.dynamic_agent.state.value)
    elif ctx.universal_agent and ctx.last_screenshot_source == "universal":
        state = str(ctx.universal_agent.state.value)
    elif ctx.agent:
        state = str(ctx.agent.state.value)
    return {
        "state": state,
        "is_killed": ctx.is_killed,
        "pending_approval": ctx.pending_approval_token is not None or ctx.active_approval_kind in ("FORM", "DYNAMIC"),
        "approval_kind": ctx.active_approval_kind,
        "scheduler_enabled": ctx.scheduler.enabled,
        "token_prefix": (ctx.pending_token_record.token[:12] + "...") if ctx.pending_token_record else None,
        "evaluation_matrix": ctx.agent.evaluation_matrix if ctx.agent else [],
        "estimated_savings": ctx.agent.estimated_savings if ctx.agent else 0.0,
    }
