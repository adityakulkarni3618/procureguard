"""Live Monitoring Dashboard and SSE Broadcaster for ProcureGuard (Agentware Safety Bonus)."""

import asyncio
from typing import AsyncGenerator, Dict, List, Optional
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel
from procureguard.approval.token_manager import TokenManager
from procureguard.audit.chain import AuditLogger, AuditRecord, verify_records_chain
from procureguard.browser.agent import ProcureGuardAgent
from procureguard.config.settings import Settings
from procureguard.core.models import AgentState, ProcurementRequest
from procureguard.policy.engine import PolicyEngine

dashboard_app = FastAPI(title="ProcureGuard Live Monitor", version="0.1.0")

# Global singleton orchestrator context for live monitoring
class DashboardContext:
    def __init__(self):
        self.settings = Settings()
        self.audit = AuditLogger(self.settings.audit_log_path)
        self.policy = PolicyEngine(self.settings, self.audit)
        self.agent: Optional[ProcureGuardAgent] = None
        self.token_manager = TokenManager()
        self.sse_subscribers: List[asyncio.Queue] = []
        self.pending_approval_token: Optional[str] = None
        self.last_winning_offer: Optional[dict] = None
        self.is_killed: bool = False

    def broadcast(self, event_type: str, data: dict) -> None:
        """Push real-time event to all connected dashboard SSE streams."""
        message = f"event: {event_type}\ndata: {JSONResponse(data).body.decode()}\n\n"
        for queue in list(self.sse_subscribers):
            try:
                queue.put_nowait(message)
            except Exception:
                self.sse_subscribers.remove(queue)

ctx = DashboardContext()


class DispatchPayload(BaseModel):
    query: str
    max_price: float = 350.0
    quantity: int = 1
    suppliers_base_url: str = "http://localhost:8000"


@dashboard_app.get("/", response_class=HTMLResponse)
def index():
    return """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>ProcureGuard Live Safety Monitor</title>
  <style>
    :root {
      --bg: #090d16;
      --card-bg: #111827;
      --border: #1f2937;
      --primary: #38bdf8;
      --danger: #ef4444;
      --success: #10b981;
      --warning: #f59e0b;
      --text: #f3f4f6;
      --text-muted: #9ca3af;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }
    body { background: var(--bg); color: var(--text); padding: 1.5rem; line-height: 1.5; }
    header { display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid var(--border); padding-bottom: 1rem; margin-bottom: 1.5rem; }
    .badge { padding: 0.25rem 0.75rem; border-radius: 9999px; font-weight: 700; font-size: 0.85rem; display: inline-flex; align-items: center; gap: 0.5rem; }
    .badge-idle { background: #374151; color: #9ca3af; }
    .badge-running { background: #0369a1; color: #bae6fd; }
    .badge-waiting { background: #854d0e; color: #fef08a; animation: pulse 1.5s infinite; }
    .badge-killed { background: #991b1b; color: #fecaca; }
    .badge-completed { background: #065f46; color: #a7f3d0; }
    @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.6; } }
    .btn { background: var(--primary); color: #0f172a; border: none; padding: 0.6rem 1.2rem; border-radius: 6px; font-weight: 700; cursor: pointer; }
    .btn-danger { background: var(--danger); color: white; }
    .btn-danger:hover { background: #dc2626; }
    .btn-success { background: var(--success); color: white; }
    .grid { display: grid; grid-template-columns: 2fr 1fr; gap: 1.5rem; }
    .card { background: var(--card-bg); border: 1px solid var(--border); border-radius: 8px; padding: 1.25rem; margin-bottom: 1.5rem; }
    h2 { font-size: 1.1rem; color: #e5e7eb; margin-bottom: 1rem; display: flex; justify-content: space-between; align-items: center; }
    #log-stream { height: 280px; overflow-y: auto; background: #030712; padding: 0.75rem; border-radius: 6px; font-size: 0.85rem; border: 1px solid var(--border); }
    .log-entry { margin-bottom: 0.4rem; border-bottom: 1px solid #111827; padding-bottom: 0.2rem; }
    .hash-chain { font-size: 0.75rem; color: #94a3b8; }
    .input-field { background: #1f2937; border: 1px solid var(--border); color: white; padding: 0.5rem; border-radius: 4px; width: 100%; margin: 0.3rem 0 0.8rem; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1 style="font-size: 1.4rem;">🛡️ ProcureGuard Live Safety Monitor</h1>
      <div style="font-size: 0.8rem; color: var(--text-muted); margin-top: 0.2rem;">
        Autonomous Browser Procurement Agent · Agentware 2026 Safety Track
      </div>
    </div>
    <div style="display: flex; gap: 1rem; align-items: center;">
      <span id="agent-state-badge" class="badge badge-idle" data-testid="live-state-badge">STATE: IDLE</span>
      <button onclick="triggerKillSwitch()" class="btn btn-danger" data-testid="emergency-kill-btn">
        🛑 EMERGENCY KILL SWITCH
      </button>
    </div>
  </header>

  <div class="grid">
    <div>
      <!-- Live Agent Telemetry -->
      <div class="card">
        <h2>Live Agent Run Controller</h2>
        <div style="display: flex; gap: 1rem; margin-bottom: 1rem;">
          <input type="text" id="query-input" value="Ergonomic Pro Mesh Chair" class="input-field" style="margin: 0;" placeholder="Search Query">
          <input type="number" id="price-input" value="300" class="input-field" style="margin: 0; width: 120px;" placeholder="Max $">
          <button onclick="dispatchRun()" class="btn" data-testid="dispatch-run-btn">Dispatch Run</button>
        </div>
        <div id="decision-summary" style="background: #030712; padding: 0.75rem; border-radius: 6px; font-size: 0.85rem; border: 1px solid var(--border);">
          <div>Active Target: <span id="telemetry-target" style="color: var(--primary);">None</span></div>
          <div>Selected Vendor: <span id="telemetry-vendor">None</span></div>
          <div>Landed Cost: <span id="telemetry-cost">$0.00</span></div>
        </div>
      </div>

      <!-- Human-In-The-Loop Approval Gate -->
      <div class="card" id="approval-gate-card" style="border-color: var(--warning);">
        <h2 style="color: var(--warning);">⚠️ Mandatory Checkout Approval Gate</h2>
        <p style="font-size: 0.85rem; color: var(--text-muted); margin-bottom: 1rem;">
          When agent halts at checkout, approve purchase using a single-use cryptographic token.
        </p>
        <div id="approval-details" style="background: #0f172a; padding: 1rem; border-radius: 6px; margin-bottom: 1rem; display: none;">
          <div style="font-size: 1.1rem; font-weight: 700; color: #facc15;" id="approval-amount">Grand Total: $0.00</div>
          <div style="font-size: 0.85rem; margin-top: 0.25rem;" id="approval-vendor">Vendor: None</div>
          <div style="font-size: 0.8rem; color: #94a3b8; margin-top: 0.25rem;" id="approval-sku">SKU: None</div>
        </div>
        <button id="approve-btn" onclick="submitHumanApproval()" class="btn btn-success" style="display: none;" data-testid="human-approve-btn">
          ✓ Authorize & Submit Order
        </button>
        <span id="gate-idle-msg" style="color: var(--text-muted); font-size: 0.85rem;">Waiting for agent to reach checkout...</span>
      </div>

      <!-- Live Event Stream -->
      <div class="card">
        <h2>Live Execution Stream (SSE)</h2>
        <div id="log-stream" data-testid="log-stream"></div>
      </div>
    </div>

    <div>
      <!-- Audit Chain Verification -->
      <div class="card">
        <h2>
          <span>Hash-Chained Audit Trail</span>
          <button onclick="verifyChain()" class="btn" style="padding: 0.3rem 0.6rem; font-size: 0.75rem;">Verify</button>
        </h2>
        <div id="verification-status" style="font-size: 0.8rem; margin-bottom: 0.5rem; color: var(--success);">
          Chain Status: Cryptographically Intact
        </div>
        <div id="audit-list" class="hash-chain" style="height: 520px; overflow-y: auto;"></div>
      </div>
    </div>
  </div>

  <script>
    const stream = document.getElementById("log-stream");
    const badge = document.getElementById("agent-state-badge");
    const auditList = document.getElementById("audit-list");

    function logMessage(text, color = "#9ca3af") {
      const div = document.createElement("div");
      div.className = "log-entry";
      div.style.color = color;
      div.innerText = `[${new Date().toLocaleTimeString()}] ${text}`;
      stream.appendChild(div);
      stream.scrollTop = stream.scrollHeight;
    }

    function setBadge(state) {
      badge.innerText = `STATE: ${state}`;
      badge.className = "badge";
      if (state.includes("WAITING")) {
        badge.classList.add("badge-waiting");
        document.getElementById("approval-gate-card").style.display = "block";
        document.getElementById("approve-btn").style.display = "inline-block";
        document.getElementById("approval-details").style.display = "block";
        document.getElementById("gate-idle-msg").style.display = "none";
      } else if (state === "KILLED") {
        badge.classList.add("badge-killed");
      } else if (state === "COMPLETED") {
        badge.classList.add("badge-completed");
      } else if (state === "IDLE") {
        badge.classList.add("badge-idle");
      } else {
        badge.classList.add("badge-running");
      }
    }

    // Connect SSE
    const evtSource = new EventSource("/api/stream");
    evtSource.addEventListener("agent_event", (e) => {
      const data = JSON.parse(e.data);
      logMessage(`${data.event_type} (${data.actor}) - ${JSON.stringify(data.payload || {})}`);
      if (data.event_type === "OFFER_SELECTED") {
        document.getElementById("telemetry-vendor").innerText = data.payload.vendor;
        document.getElementById("telemetry-cost").innerText = `$${data.payload.total_landed_cost}`;
        document.getElementById("approval-amount").innerText = `Grand Total: $${data.payload.total_landed_cost}`;
        document.getElementById("approval-vendor").innerText = `Vendor: ${data.payload.vendor}`;
        document.getElementById("approval-sku").innerText = `Winning SKU: ${data.payload.winning_sku}`;
      }
      if (data.event_type === "CHECKOUT_REACHED_WAITING_FOR_APPROVAL") {
        setBadge("WAITING_FOR_HUMAN_APPROVAL");
      }
      if (data.event_type === "KILL_SWITCH_TRIGGERED") {
        setBadge("KILLED");
      }
      if (data.event_type === "ORDER_FINALIZED") {
        setBadge("COMPLETED");
        document.getElementById("approve-btn").style.display = "none";
      }
      fetchAudit();
    });

    async function dispatchRun() {
      const q = document.getElementById("query-input").value;
      const p = parseFloat(document.getElementById("price-input").value);
      document.getElementById("telemetry-target").innerText = q;
      setBadge("RUNNING");
      logMessage(`Dispatching procurement run for '${q}'...`, "#38bdf8");

      const res = await fetch("/api/dispatch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query: q, max_price: p, quantity: 1 })
      });
      const data = await res.json();
      logMessage(`Dispatch accepted: ${data.status}`, "#10b981");
    }

    async function triggerKillSwitch() {
      logMessage("TRIGGERING EMERGENCY KILL SWITCH...", "#ef4444");
      await fetch("/api/kill", { method: "POST" });
      setBadge("KILLED");
    }

    async function submitHumanApproval() {
      logMessage("Human operator submitting single-use authorization token...", "#10b981");
      const res = await fetch("/api/approve", { method: "POST" });
      const data = await res.json();
      logMessage(`Approval result: ${JSON.stringify(data)}`, "#10b981");
      document.getElementById("approve-btn").style.display = "none";
    }

    async function fetchAudit() {
      const res = await fetch("/api/audit");
      const data = await res.json();
      auditList.innerHTML = data.records.map(r => `
        <div style="margin-bottom: 0.5rem; padding: 0.4rem; background: #030712; border-radius: 4px; border-left: 2px solid #38bdf8;">
          <div style="font-weight: 700; color: #e2e8f0;">#${r.sequence} ${r.event_type}</div>
          <div style="color: #64748b;">SHA: ${r.hash.slice(0, 16)}...</div>
          <div style="color: #475569; font-size: 0.7rem;">Prev: ${r.previous_hash.slice(0, 16)}...</div>
        </div>
      `).reverse().join("");
    }

    async function verifyChain() {
      const res = await fetch("/api/verify");
      const data = await res.json();
      const el = document.getElementById("verification-status");
      if (data.is_valid) {
        el.innerText = `Chain Valid: ${data.count} blocks verified without tampering.`;
        el.style.color = "var(--success)";
      } else {
        el.innerText = `Tampering Detected: ${data.error}`;
        el.style.color = "var(--danger)";
      }
    }

    fetchAudit();
  </script>
</body>
</html>"""


@dashboard_app.get("/api/stream")
async def sse_event_stream(request: Request):
    """Server-Sent Events endpoint streaming live agent telemetry to dashboard."""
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
    """Trigger a procurement run with live telemetry streaming."""
    ctx.is_killed = False
    req = ProcurementRequest(
        query=payload.query,
        max_price_per_unit=payload.max_price,
        quantity=payload.quantity,
    )

    ctx.agent = ProcureGuardAgent(ctx.settings, ctx.policy, ctx.audit)

    # Intercept agent logging to broadcast to SSE
    orig_log = ctx.audit.log
    def hooked_log(event_type: str, actor: str, p: Optional[dict] = None) -> AuditRecord:
        rec = orig_log(event_type, actor, p)
        ctx.broadcast("agent_event", {"event_type": event_type, "actor": actor, "payload": p or {}, "hash": rec.hash})
        return rec
    ctx.audit.log = hooked_log

    # Launch in background task so API responds immediately
    async def run_worker():
        try:
            winning = await ctx.agent.execute_procurement_run(
                request=req,
                base_url=payload.suppliers_base_url,
            )
            # Create pending human approval token
            token_rec = ctx.token_manager.issue_token(winning.vendor_name, winning.total_landed_cost)
            ctx.pending_approval_token = token_rec.token
        except Exception as e:
            ctx.broadcast("agent_event", {"event_type": "ERROR", "actor": "system", "payload": {"error": str(e)}})

    asyncio.create_task(run_worker())
    return {"status": "DISPATCHED", "query": payload.query}


@dashboard_app.post("/api/approve")
async def approve_checkout():
    """Human-in-the-loop authorization button handler."""
    if not ctx.agent or not ctx.pending_approval_token:
        raise HTTPException(status_code=400, detail="No agent run awaiting human authorization.")

    token = ctx.pending_approval_token
    ctx.token_manager.validate_and_consume(token)
    res = await ctx.agent.approve_and_finalize(token, token)
    return {"status": "APPROVED", "result": res}


@dashboard_app.post("/api/kill")
async def emergency_kill():
    """Emergency kill switch endpoint."""
    ctx.is_killed = True
    if ctx.agent:
        await ctx.agent.kill(reason="Triggered via Live Monitoring Dashboard")
    ctx.broadcast("agent_event", {"event_type": "KILL_SWITCH_TRIGGERED", "actor": "human_operator", "payload": {}})
    return {"status": "KILLED"}


@dashboard_app.get("/api/audit")
def get_audit_trail():
    records = ctx.audit.get_all_records()
    return {"count": len(records), "records": [r.model_dump() for r in records[-30:]]}


@dashboard_app.get("/api/verify")
def verify_ledger():
    records = ctx.audit.get_all_records()
    is_valid, err = verify_records_chain(records)
    return {"is_valid": is_valid, "error": err, "count": len(records)}


@dashboard_app.get("/api/status")
def get_status():
    state = str(ctx.agent.state) if ctx.agent else "IDLE"
    return {
        "state": state,
        "is_killed": ctx.is_killed,
        "pending_approval": ctx.pending_approval_token is not None,
    }
