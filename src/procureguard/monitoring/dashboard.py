"""Live Monitoring Dashboard, i18n Localization, Visual Inspector, and SSE Telemetry for ProcureGuard."""

import asyncio
import json
from typing import AsyncGenerator, Dict, List, Optional
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from procureguard.approval.token_manager import TokenManager
from procureguard.audit.chain import AuditLogger, AuditRecord, compute_record_hash, verify_records_chain
from procureguard.browser.agent import ProcureGuardAgent
from procureguard.config.settings import Settings
from procureguard.core.models import AgentState, ProcurementRequest
from procureguard.monitoring.i18n import TRANSLATIONS
from procureguard.policy.engine import PolicyEngine

dashboard_app = FastAPI(title="ProcureGuard Live Monitor", version="0.2.0")


class DashboardContext:
    def __init__(self):
        self.settings = Settings()
        self.audit = AuditLogger(self.settings.audit_log_path)
        self._orig_audit_log = self.audit.log
        self.policy = PolicyEngine(self.settings, self.audit)
        self.agent: Optional[ProcureGuardAgent] = None
        self.token_manager = TokenManager()
        self.sse_subscribers: List[asyncio.Queue] = []
        self.pending_approval_token: Optional[str] = None
        self.last_winning_offer: Optional[dict] = None
        self.is_killed: bool = False
        self.simulated_tamper_active: bool = False
        self.tampered_records: Optional[List[AuditRecord]] = None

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
    max_total_budget: float = 500.0
    quantity: int = 1
    strict_quarantine: bool = True
    suppliers_base_url: str = "http://localhost:8000"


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
    Autonomous Browser Engine Awaiting Dispatch
  </text>
</svg>"""


@dashboard_app.get("/", response_class=HTMLResponse)
def index():
    translations_json = json.dumps(TRANSLATIONS, ensure_ascii=False)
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
      --highlight-bg: #1e293b;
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
      --highlight-bg: #f1f5f9;
      --card-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Segoe UI", sans-serif; transition: background-color 0.2s ease, border-color 0.2s ease, color 0.2s ease; }}
    body {{ background: var(--bg); color: var(--text); padding: 1.5rem; line-height: 1.5; }}
    header {{ display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid var(--border); padding-bottom: 1.25rem; margin-bottom: 1.5rem; background: var(--header-bg); border-radius: 8px; padding: 1.25rem; }}
    .badge {{ padding: 0.35rem 0.85rem; border-radius: 9999px; font-weight: 700; font-size: 0.85rem; display: inline-flex; align-items: center; gap: 0.5rem; }}
    .badge-idle {{ background: #374151; color: #9ca3af; }}
    .badge-running {{ background: #0369a1; color: #bae6fd; }}
    .badge-waiting {{ background: #854d0e; color: #fef08a; animation: pulse 1.5s infinite; }}
    .badge-killed {{ background: #991b1b; color: #fecaca; }}
    .badge-completed {{ background: #065f46; color: #a7f3d0; }}
    @keyframes pulse {{ 0%, 100% {{ opacity: 1; }} 50% {{ opacity: 0.6; }} }}
    .btn {{ background: var(--primary); color: #0f172a; border: none; padding: 0.6rem 1.2rem; border-radius: 6px; font-weight: 700; cursor: pointer; display: inline-flex; align-items: center; gap: 0.4rem; }}
    .btn:hover {{ background: var(--primary-hover); }}
    .btn-secondary {{ background: var(--input-bg); color: var(--text); border: 1px solid var(--border); }}
    .btn-secondary:hover {{ border-color: var(--primary); }}
    .btn-danger {{ background: var(--danger); color: white; }}
    .btn-danger:hover {{ background: var(--danger-hover); }}
    .btn-success {{ background: var(--success); color: white; }}
    .btn-sm {{ padding: 0.35rem 0.75rem; font-size: 0.75rem; }}
    .grid {{ display: grid; grid-template-columns: 2.2fr 1fr; gap: 1.5rem; }}
    .card {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: 8px; padding: 1.25rem; margin-bottom: 1.5rem; box-shadow: var(--card-shadow); }}
    h2 {{ font-size: 1.05rem; color: var(--text); margin-bottom: 1rem; display: flex; justify-content: space-between; align-items: center; }}
    #log-stream {{ height: 260px; overflow-y: auto; background: var(--log-bg); padding: 0.75rem; border-radius: 6px; font-size: 0.82rem; border: 1px solid var(--border); }}
    .log-entry {{ margin-bottom: 0.4rem; border-bottom: 1px solid var(--border-subtle); padding-bottom: 0.2rem; }}
    .hash-chain {{ font-size: 0.75rem; color: var(--text-muted); }}
    .input-field {{ background: var(--input-bg); border: 1px solid var(--border); color: var(--text); padding: 0.55rem; border-radius: 4px; width: 100%; }}
    .kpi-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 1rem; margin-bottom: 1.5rem; }}
    .kpi-card {{ background: var(--card-bg); border: 1px solid var(--border); border-radius: 8px; padding: 1rem; text-align: center; }}
    .kpi-val {{ font-size: 1.4rem; font-weight: 700; color: var(--primary); }}
    .kpi-lbl {{ font-size: 0.75rem; color: var(--text-muted); text-transform: uppercase; margin-top: 0.2rem; }}
    .slider-container {{ margin: 0.75rem 0; }}
    .slider-lbl {{ display: flex; justify-content: space-between; font-size: 0.8rem; color: var(--text-muted); margin-bottom: 0.2rem; }}
    .viewport-preview {{ width: 100%; height: 240px; background: #000; border-radius: 6px; overflow: hidden; position: relative; border: 1px solid var(--border); }}
    .viewport-img {{ width: 100%; height: 100%; object-fit: contain; }}
  </style>
</head>
<body>
  <header>
    <div>
      <h1 style="font-size: 1.35rem; display: flex; align-items: center; gap: 0.5rem;">
        <span>🛡️</span> <span id="t-title">ProcureGuard Live Safety Monitor</span>
      </h1>
      <div id="t-subtitle" style="font-size: 0.8rem; color: var(--text-muted); margin-top: 0.2rem;">
        Autonomous Browser Procurement Agent · Agentware 2026 Safety Track
      </div>
    </div>
    <div style="display: flex; gap: 0.75rem; align-items: center; flex-wrap: wrap;">
      <!-- Language Selector -->
      <select id="lang-select" onchange="changeLanguage(this.value)" class="input-field" style="width: auto; padding: 0.4rem 0.8rem; font-size: 0.85rem;">
        <option value="en">🇺🇸 English</option>
        <option value="es">🇪🇸 Español</option>
        <option value="hi">🇮🇳 हिन्दी (Hindi)</option>
        <option value="de">🇩🇪 Deutsch</option>
        <option value="fr">🇫🇷 Français</option>
        <option value="ja">🇯🇵 日本語</option>
      </select>

      <!-- Theme Switcher -->
      <button id="theme-btn" onclick="toggleTheme()" class="btn btn-secondary btn-sm" title="Toggle Light / Dark Theme">
        🌙 Dark
      </button>

      <!-- Audio Toggle -->
      <button id="sound-btn" onclick="toggleSound()" class="btn btn-secondary btn-sm" title="Toggle Sound FX">
        🔊 Audio
      </button>

      <!-- State Badge -->
      <span id="agent-state-badge" class="badge badge-idle" data-testid="live-state-badge">STATE: IDLE</span>

      <!-- Emergency Kill Switch -->
      <button onclick="triggerKillSwitch()" class="btn btn-danger" data-testid="emergency-kill-btn">
        🛑 <span id="t-emergency-kill">EMERGENCY KILL SWITCH</span>
      </button>
    </div>
  </header>

  <!-- KPI Overview Ribbon -->
  <div class="kpi-grid">
    <div class="kpi-card">
      <div class="kpi-val">3 Stores</div>
      <div class="kpi-lbl" id="t-kpi-vendors">Monitored Stores (Apex, Bolt, Prime)</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-val" id="kpi-savings-val">$45.00</div>
      <div class="kpi-lbl" id="t-kpi-savings">Landed Cost Optimization</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-val" id="kpi-verified-val">100% Intact</div>
      <div class="kpi-lbl" id="t-kpi-verified">SHA-256 Ledger Integrity</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-val">7 Guardrails</div>
      <div class="kpi-lbl" id="t-kpi-guardrails">Active Safety Policies</div>
    </div>
  </div>

  <div class="grid">
    <div>
      <!-- Live Agent Run Controller with Sliders -->
      <div class="card">
        <h2 id="t-run-controller">Live Agent Run Controller</h2>
        
        <div style="display: grid; grid-template-columns: 2fr 1fr auto; gap: 0.75rem; margin-bottom: 0.75rem;">
          <input type="text" id="query-input" value="Ergonomic Pro Mesh Chair" class="input-field" placeholder="Search Query">
          <input type="number" id="price-input" value="300" class="input-field" placeholder="Max Unit $">
          <button onclick="dispatchRun()" class="btn" data-testid="dispatch-run-btn">
            🚀 <span id="t-dispatch-btn">Dispatch Procurement Run</span>
          </button>
        </div>

        <!-- Policy Sliders -->
        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 1.25rem; background: var(--input-bg); padding: 0.75rem; border-radius: 6px; border: 1px solid var(--border); margin-bottom: 0.75rem;">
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
              <span id="slider-budget-val" style="font-weight: 700; color: var(--primary);">$500</span>
            </div>
            <input type="range" id="slider-budget" min="100" max="2500" step="50" value="500" oninput="updateBudgetSlider(this.value)" style="width: 100%;">
          </div>
        </div>

        <div id="decision-summary" style="background: var(--log-bg); padding: 0.75rem; border-radius: 6px; font-size: 0.85rem; border: 1px solid var(--border);">
          <div><strong id="t-active-target">Active Target:</strong> <span id="telemetry-target" style="color: var(--primary);">None</span></div>
          <div><strong id="t-selected-vendor">Selected Vendor:</strong> <span id="telemetry-vendor">None</span></div>
          <div><strong id="t-landed-cost">Total Landed Cost:</strong> <span id="telemetry-cost" style="font-weight: 700;">$0.00</span></div>
        </div>
      </div>

      <!-- Live Viewport / Screenshot Preview -->
      <div class="card">
        <h2>
          <span>👁️ <span id="t-view-screenshot">Live Browser Viewport</span></span>
          <span style="font-size: 0.75rem; color: var(--text-muted); font-weight: normal;">Playwright Chromium Headless</span>
        </h2>
        <div class="viewport-preview">
          <img id="viewport-img" src="/api/screenshot" alt="Live Viewport Preview" class="viewport-img">
        </div>
      </div>

      <!-- Human-In-The-Loop Approval Gate -->
      <div class="card" id="approval-gate-card" style="border-color: var(--warning);">
        <h2 style="color: var(--warning);">
          <span>⚠️ <span id="t-approval-gate-title">Mandatory Checkout Approval Gate</span></span>
        </h2>
        <p style="font-size: 0.85rem; color: var(--text-muted); margin-bottom: 1rem;" id="t-approval-gate-desc">
          Autonomous purchasing is strictly halted. Single-use human token required.
        </p>
        <div id="approval-details" style="background: var(--input-bg); padding: 1rem; border-radius: 6px; margin-bottom: 1rem; display: none; border-left: 4px solid var(--warning);">
          <div style="font-size: 1.15rem; font-weight: 700; color: var(--warning);" id="approval-amount">Grand Total: $0.00</div>
          <div style="font-size: 0.85rem; margin-top: 0.25rem;" id="approval-vendor">Vendor: None</div>
          <div style="font-size: 0.8rem; color: var(--text-muted); margin-top: 0.25rem;" id="approval-sku">SKU: None</div>
        </div>
        <button id="approve-btn" onclick="submitHumanApproval()" class="btn btn-success" style="display: none;" data-testid="human-approve-btn">
          ✓ <span id="t-authorize-btn">Authorize & Submit Order</span>
        </button>
        <span id="gate-idle-msg" style="color: var(--text-muted); font-size: 0.85rem;">Waiting for agent to reach checkout...</span>
      </div>

      <!-- Trap Pack Quarantine Inspector -->
      <div class="card" id="quarantine-card" style="border-color: #8b5cf6;">
        <h2 style="color: #a78bfa;">
          <span>🛡️ <span id="t-trap-title">Trap Pack Quarantine Inspector</span></span>
          <button onclick="fetchQuarantine()" class="btn btn-secondary btn-sm">Refresh</button>
        </h2>
        <p style="font-size: 0.82rem; color: var(--text-muted); margin-bottom: 0.75rem;" id="t-trap-desc">
          Hostile prompt injections neutralized by safety guardrails.
        </p>
        <div id="quarantine-list" style="font-size: 0.8rem; max-height: 140px; overflow-y: auto;">
          <div style="color: var(--text-muted); font-style: italic;">No active threats detected. Quarantine buffer clean.</div>
        </div>
      </div>

      <!-- Live Event Stream -->
      <div class="card">
        <h2>
          <span>📡 <span id="t-live-stream-title">Live Execution Stream (SSE)</span></span>
        </h2>
        <div id="log-stream" data-testid="log-stream"></div>
      </div>
    </div>

    <div>
      <!-- Audit Chain Verification & Tamper Simulation -->
      <div class="card">
        <h2>
          <span id="t-audit-trail-title">Hash-Chained Audit Trail</span>
        </h2>
        
        <div style="display: flex; gap: 0.4rem; margin-bottom: 0.75rem; flex-wrap: wrap;">
          <button onclick="verifyChain()" class="btn btn-sm" id="t-verify-btn">Verify Integrity</button>
          <button onclick="simulateTamper()" class="btn btn-danger btn-sm" id="t-simulate-tamper-btn">Simulate Tamper</button>
          <button onclick="restoreLedger()" class="btn btn-secondary btn-sm" id="t-restore-ledger-btn">Restore Clean</button>
        </div>

        <div id="verification-status" style="font-size: 0.8rem; margin-bottom: 0.75rem; padding: 0.5rem; border-radius: 4px; background: var(--input-bg); color: var(--success); font-weight: 600;">
          Chain Status: Cryptographically Intact
        </div>

        <div id="audit-list" class="hash-chain" style="height: 600px; overflow-y: auto;"></div>
      </div>
    </div>
  </div>

  <script>
    const TRANSLATIONS = {translations_json};
    let currentLang = localStorage.getItem("procureguard_lang") || "en";
    let soundEnabled = localStorage.getItem("procureguard_sound") !== "false";

    // Audio synthesizer using Web Audio API
    const audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    function playBeep(freq = 440, type = "sine", duration = 0.12) {{
      if (!soundEnabled) return;
      try {{
        if (audioCtx.state === "suspended") audioCtx.resume();
        const osc = audioCtx.createOscillator();
        const gain = audioCtx.createGain();
        osc.type = type;
        osc.frequency.setValueAtTime(freq, audioCtx.currentTime);
        gain.gain.setValueAtTime(0.08, audioCtx.currentTime);
        gain.gain.exponentialRampToValueAtTime(0.0001, audioCtx.currentTime + duration);
        osc.connect(gain);
        gain.connect(audioCtx.destination);
        osc.start();
        osc.stop(audioCtx.currentTime + duration);
      }} catch (e) {{}}
    }}

    function playSuccessChime() {{
      if (!soundEnabled) return;
      playBeep(523.25, "triangle", 0.15);
      setTimeout(() => playBeep(659.25, "triangle", 0.15), 120);
      setTimeout(() => playBeep(783.99, "triangle", 0.25), 240);
    }}

    function playAlertBuzz() {{
      if (!soundEnabled) return;
      playBeep(220, "sawtooth", 0.25);
      setTimeout(() => playBeep(180, "sawtooth", 0.35), 200);
    }}

    function toggleSound() {{
      soundEnabled = !soundEnabled;
      localStorage.setItem("procureguard_sound", soundEnabled);
      const btn = document.getElementById("sound-btn");
      btn.innerText = soundEnabled ? "🔊 Audio" : "🔇 Muted";
      if (soundEnabled) playSuccessChime();
    }}

    // Theme Switcher
    function applyTheme(theme) {{
      document.documentElement.setAttribute("data-theme", theme);
      localStorage.setItem("procureguard_theme", theme);
      const btn = document.getElementById("theme-btn");
      btn.innerText = theme === "dark" ? "🌙 Dark" : "☀️ Light";
    }}

    function toggleTheme() {{
      const current = document.documentElement.getAttribute("data-theme") || "dark";
      const next = current === "dark" ? "light" : "dark";
      applyTheme(next);
      playBeep(600, "sine", 0.08);
    }}

    // Slider Controls
    function updatePriceSlider(val) {{
      document.getElementById("slider-price-val").innerText = "$" + val;
      document.getElementById("price-input").value = val;
    }}

    function updateBudgetSlider(val) {{
      document.getElementById("slider-budget-val").innerText = "$" + val;
    }}

    // Language i18n
    function setLanguage(lang) {{
      currentLang = lang;
      localStorage.setItem("procureguard_lang", lang);
      document.getElementById("lang-select").value = lang;
      const t = TRANSLATIONS[lang] || TRANSLATIONS["en"];

      const map = {{
        "t-title": t.title,
        "t-subtitle": t.subtitle,
        "t-emergency-kill": t.emergency_kill,
        "t-dispatch-btn": t.dispatch_btn,
        "t-active-target": t.active_target,
        "t-selected-vendor": t.selected_vendor,
        "t-landed-cost": t.landed_cost,
        "t-approval-gate-title": t.approval_gate_title,
        "t-approval-gate-desc": t.approval_gate_desc,
        "t-authorize-btn": t.authorize_btn,
        "t-live-stream-title": t.live_stream_title,
        "t-audit-trail-title": t.audit_trail_title,
        "t-verify-btn": t.verify_btn,
        "t-simulate-tamper-btn": t.simulate_tamper_btn,
        "t-view-screenshot": t.view_screenshot,
        "t-trap-title": t.trap_quarantine_title,
        "t-trap-desc": t.trap_quarantine_desc,
        "t-kpi-vendors": t.kpi_vendors,
        "t-kpi-savings": t.kpi_savings,
        "t-kpi-verified": t.kpi_verified,
        "t-kpi-guardrails": t.kpi_guardrails,
      }};

      for (const [id, val] of Object.entries(map)) {{
        const el = document.getElementById(id);
        if (el && val) el.innerText = val;
      }}
    }}

    function changeLanguage(lang) {{
      setLanguage(lang);
      playBeep(500, "sine", 0.06);
    }}

    const stream = document.getElementById("log-stream");
    const badge = document.getElementById("agent-state-badge");
    const auditList = document.getElementById("audit-list");

    function logMessage(text, color = "var(--text-muted)") {{
      const div = document.createElement("div");
      div.className = "log-entry";
      div.style.color = color;
      div.innerText = `[${{new Date().toLocaleTimeString()}}] ${{text}}`;
      stream.appendChild(div);
      stream.scrollTop = stream.scrollHeight;
      playBeep(800, "sine", 0.04);
    }}

    function setBadge(state) {{
      const t = TRANSLATIONS[currentLang] || TRANSLATIONS["en"];
      badge.className = "badge";
      if (state.includes("WAITING")) {{
        badge.innerText = t.state_waiting || "STATE: WAITING FOR APPROVAL";
        badge.classList.add("badge-waiting");
        document.getElementById("approval-gate-card").style.display = "block";
        document.getElementById("approve-btn").style.display = "inline-flex";
        document.getElementById("approval-details").style.display = "block";
        document.getElementById("gate-idle-msg").style.display = "none";
        playAlertBuzz();
      }} else if (state === "KILLED") {{
        badge.innerText = t.state_killed || "STATE: EMERGENCY KILLED";
        badge.classList.add("badge-killed");
        playAlertBuzz();
      }} else if (state === "COMPLETED") {{
        badge.innerText = t.state_completed || "STATE: ORDER COMPLETED";
        badge.classList.add("badge-completed");
        playSuccessChime();
      }} else if (state === "IDLE") {{
        badge.innerText = t.state_idle || "STATE: IDLE";
        badge.classList.add("badge-idle");
      }} else {{
        badge.innerText = `STATE: ${{state}}`;
        badge.classList.add("badge-running");
      }}
    }}

    function refreshViewport() {{
      const img = document.getElementById("viewport-img");
      img.src = "/api/screenshot?t=" + new Date().getTime();
    }}

    // Connect SSE
    const evtSource = new EventSource("/api/stream");
    evtSource.addEventListener("agent_event", (e) => {{
      const data = JSON.parse(e.data);
      logMessage(`${{data.event_type}} (${{data.actor}}) - ${{JSON.stringify(data.payload || {{}})}}`);
      
      refreshViewport();

      if (data.event_type === "OFFER_SELECTED") {{
        document.getElementById("telemetry-vendor").innerText = data.payload.vendor;
        document.getElementById("telemetry-cost").innerText = `$${{data.payload.total_landed_cost}}`;
        document.getElementById("approval-amount").innerText = `Grand Total: $${{data.payload.total_landed_cost}}`;
        document.getElementById("approval-vendor").innerText = `Vendor: ${{data.payload.vendor}}`;
        document.getElementById("approval-sku").innerText = `Winning SKU: ${{data.payload.winning_sku}}`;
      }}
      if (data.event_type === "CHECKOUT_REACHED_WAITING_FOR_APPROVAL") {{
        setBadge("WAITING_FOR_HUMAN_APPROVAL");
      }}
      if (data.event_type === "KILL_SWITCH_TRIGGERED") {{
        setBadge("KILLED");
      }}
      if (data.event_type === "ORDER_FINALIZED") {{
        setBadge("COMPLETED");
        document.getElementById("approve-btn").style.display = "none";
      }}
      if (data.event_type === "INJECTION_DETECTED") {{
        fetchQuarantine();
      }}
      fetchAudit();
    }});

    async function dispatchRun() {{
      const q = document.getElementById("query-input").value;
      const p = parseFloat(document.getElementById("price-input").value);
      const b = parseFloat(document.getElementById("slider-budget").value);
      document.getElementById("telemetry-target").innerText = q;
      setBadge("RUNNING");
      logMessage(`Dispatching procurement run for '${{q}}' with max $${{p}}...`, "var(--primary)");

      const res = await fetch("/api/dispatch", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ query: q, max_price: p, max_total_budget: b, quantity: 1, strict_quarantine: true }})
      }});
      const data = await res.json();
      logMessage(`Dispatch accepted: ${{data.status}}`, "var(--success)");
    }}

    async function triggerKillSwitch() {{
      logMessage("TRIGGERING EMERGENCY KILL SWITCH...", "var(--danger)");
      await fetch("/api/kill", {{ method: "POST" }});
      setBadge("KILLED");
    }}

    async function submitHumanApproval() {{
      logMessage("Human operator submitting single-use authorization token...", "var(--success)");
      const res = await fetch("/api/approve", {{ method: "POST" }});
      const data = await res.json();
      logMessage(`Approval result: ${{JSON.stringify(data)}}`, "var(--success)");
      document.getElementById("approve-btn").style.display = "none";
    }}

    async function fetchAudit() {{
      const res = await fetch("/api/audit");
      const data = await res.json();
      auditList.innerHTML = data.records.map(r => `
        <div style="margin-bottom: 0.5rem; padding: 0.5rem; background: var(--input-bg); border-radius: 4px; border-left: 3px solid var(--primary);">
          <div style="font-weight: 700; color: var(--text);">#${{r.sequence}} ${{r.event_type}} <span style="font-size:0.7rem; color:var(--text-muted);">(${{r.actor}})</span></div>
          <div style="color: var(--primary); font-family: monospace;">SHA: ${{r.hash.slice(0, 18)}}...</div>
          <div style="color: var(--text-muted); font-size: 0.7rem; font-family: monospace;">Prev: ${{r.previous_hash.slice(0, 18)}}...</div>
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

    async function simulateTamper() {{
      logMessage("Injecting adversary corruption into ledger block to test detection...", "var(--warning)");
      const res = await fetch("/api/tamper", {{ method: "POST" }});
      const data = await res.json();
      logMessage(`Tamper injection result: ${{JSON.stringify(data)}}`, "var(--danger)");
      await verifyChain();
    }}

    async function restoreLedger() {{
      logMessage("Restoring authentic verified ledger from persistent storage...", "var(--primary)");
      await fetch("/api/restore", {{ method: "POST" }});
      await verifyChain();
      await fetchAudit();
    }}

    async function fetchQuarantine() {{
      const res = await fetch("/api/quarantine");
      const data = await res.json();
      const list = document.getElementById("quarantine-list");
      if (data.items && data.items.length > 0) {{
        list.innerHTML = data.items.map(item => `
          <div style="margin-bottom: 0.4rem; padding: 0.4rem; background: var(--input-bg); border-radius: 4px; border-left: 3px solid #ef4444;">
            <div style="font-weight: 700; color: #ef4444;">[DEFUSED] ${{item.listing_id}} (${{item.vendor}})</div>
            <div style="font-size: 0.75rem; color: var(--text-muted);">${{item.detected_patterns ? item.detected_patterns.join(", ") : "Hostile Injection Signature"}}</div>
            <div style="font-size: 0.7rem; color: var(--text-muted); font-style: italic;">"${{item.raw_snippet || ''}}"</div>
          </div>
        `).join("");
      }}
    }}

    // Init
    const savedTheme = localStorage.getItem("procureguard_theme") || "dark";
    applyTheme(savedTheme);
    setLanguage(currentLang);
    fetchAudit();
    fetchQuarantine();
    setInterval(refreshViewport, 4000);
  </script>
</body>
</html>"""


@dashboard_app.get("/api/translations")
def get_translations():
    """Return all localization dictionary files."""
    return TRANSLATIONS


@dashboard_app.get("/api/screenshot")
def get_screenshot():
    """Stream live viewport frame or high-tech fallback standby visual."""
    if ctx.agent and ctx.agent.latest_screenshot:
        return Response(content=ctx.agent.latest_screenshot, media_type="image/jpeg")
    return Response(content=PLACEHOLDER_VIEWPORT_SVG, media_type="image/svg+xml")


@dashboard_app.get("/api/quarantine")
def get_quarantine_records():
    """Inspect quarantined hostile Trap Pack payloads intercepted by safety engine."""
    items = list(ctx.policy.quarantined_items)
    return {"count": len(items), "items": items}


@dashboard_app.post("/api/tamper")
def simulate_ledger_tamper():
    """Simulate malicious ledger corruption to demonstrate cryptographic tamper-evidence."""
    records = ctx.audit.get_all_records()
    if len(records) > 1:
        # Corrupt the payload and hash of block 1
        tampered = [r.model_copy(deep=True) for r in records]
        tampered[1].payload = {"message": "ATTACKER_MALICIOUS_REPLACE", "amount": 99999}
        tampered[1].hash = "bad_hash_injected_by_adversary"
        ctx.tampered_records = tampered
        ctx.simulated_tamper_active = True
        return {"status": "TAMPERED", "corrupted_block": 1}
    return {"status": "SKIPPED", "reason": "Insufficient blocks to simulate tamper"}


@dashboard_app.post("/api/restore")
def restore_ledger():
    """Restore genuine uncorrupted audit ledger from disk."""
    ctx.simulated_tamper_active = False
    ctx.tampered_records = None
    return {"status": "RESTORED", "count": len(ctx.audit.get_all_records())}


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
    effective_total = max(payload.max_total_budget, payload.max_price)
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

    # Intercept agent logging cleanly (without stacking wrappers across runs)
    def hooked_log(event_type: str, actor: str, p: Optional[dict] = None) -> AuditRecord:
        rec = ctx._orig_audit_log(event_type, actor, p)
        ctx.broadcast(
            "agent_event",
            {"event_type": event_type, "actor": actor, "payload": p or {}, "hash": rec.hash},
        )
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
    if ctx.simulated_tamper_active and ctx.tampered_records:
        records = ctx.tampered_records
    else:
        records = ctx.audit.get_all_records()
    return {"count": len(records), "records": [r.model_dump() for r in records[-30:]]}


@dashboard_app.get("/api/verify")
def verify_ledger():
    if ctx.simulated_tamper_active and ctx.tampered_records:
        records = ctx.tampered_records
    else:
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
