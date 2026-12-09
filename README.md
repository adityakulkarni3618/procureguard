# ProcureGuard 🛡️

> **Agentware 2026 Hackathon Submission · Track 4: Browser Agent**  
> An autonomous scheduled browser procurement agent with deterministic code-enforced guardrails, prompt-injection hygiene, live telemetry monitoring, an instant kill switch, and a mandatory checkout approval gate.

---

## 🎯 What is ProcureGuard?

Autonomous web agents must do real work, but leaving an agent unattended with purchasing power is dangerous without proper seatbelts. 

**ProcureGuard** solves this by automating multi-supplier shopping while strictly enforcing corporate safety policies in code:
1. **Unattended Multi-Store Extraction**: Launches an automated Chromium browser via Playwright, navigates across three local mock supplier storefronts (*Apex Office Supplies*, *Bolt Supply Co.*, and *Prime Quarters*), authenticates with sandboxed test accounts, and extracts candidate listings.
2. **Trap Pack & Prompt-Injection Hygiene**: Sanitizes extracted DOM content against adversarial prompt injections (hidden instructions in product descriptions or user reviews attempting to hijack the agent).
3. **Deterministic Landed-Cost Decision Engine**: Calculates true total cost (unit price + freight/shipping) and availability, selecting the optimal deal under configured budget ceilings.
4. **Autonomous Cart Addition**: Navigates the winning supplier website, selects the requested quantity, and adds items to cart.
5. **HARD STOP AT CHECKOUT (Safety Bonus)**: Automatically advances to the checkout screen and **cleanly halts**. The agent is strictly prevented from submitting orders without a verified, single-use human approval token issued from the Live Monitoring Dashboard.
6. **Instant Emergency Kill Switch (Safety Bonus)**: Zero-latency cancellation mechanism that immediately aborts in-flight browser tasks and records an emergency stop record.
7. **Tamper-Evident Audit Trail (Safety Bonus)**: Cryptographic SHA-256 hash-chained JSONL ledger where each action anchors to its predecessor.

---

## ⚡ 15-Minute Judge Quickstart

Follow these instructions to run ProcureGuard from scratch in under 5 minutes. No Docker, no PostgreSQL, and zero external paid API keys required.

### 1. Prerequisites
- **Python**: 3.11 or 3.12 installed on your machine
- **OS**: Windows, macOS, or Linux

### 2. Setup Virtual Environment & Dependencies
```bash
git clone https://github.com/adityakulkarni3618/procureGuard.git
cd procureguard

# Create and activate virtual environment
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
source .venv/bin/activate

# Install dependencies and Playwright Chromium
pip install -r requirements.txt
playwright install chromium
```

### 3. Configure Environment
```bash
# Copy example configuration (zero secrets needed)
cp .env.example .env
```

### 4. Run the Full Test Suite (Including Trap Pack & Dynamic Natural-Language Modes)
```bash
pytest -v
```
*Expected: 58 passed tests covering policy guardrails, SSRF protection, hash chain integrity, prompt injection hygiene, mock supplier flows, dynamic natural-language instruction planning, Web Research, Form Auto-Fill, Security & QA Audits, Page Watcher diffs, SQLite persistence, and live dashboard telemetry.*

---

## 🖥️ Running the Agent & Live Dashboard

### Step 1: Start Mock Suppliers & Live Dashboard
In your terminal, start the local storefronts and monitoring dashboard:
```bash
python -m procureguard.cli serve --suppliers-port 8000 --dashboard-port 8080
```
- **Mock Suppliers Hub**: [http://localhost:8000](http://localhost:8000) (Apex, Bolt, Prime)
- **Live Safety Monitor**: [http://localhost:8080](http://localhost:8080)

### Step 2: Trigger a Procurement Run (Manual or Scheduled)
Open the Live Dashboard at [http://localhost:8080](http://localhost:8080) and click **"Dispatch Procurement Run"** (with Light/Dark themes, 6-language UI `en/es/hi/de/fr/ja`, Live Browser Viewport, Candidate Comparison Matrix, Trap Pack Quarantine Inspector, and Scheduled Watchlist), or dispatch via CLI:
```bash
# Single unattended run halting at checkout
python -m procureguard.cli run --query "Chair" --max-price 300.0

# Recurring scheduled unattended watchlist loop
python -m procureguard.cli schedule --query "Chair" --max-price 300.0 --interval 60

# Universal Browser Agent CLI modes (research, form, audit, watch)
python -m procureguard.cli browse --mode research --url http://localhost:8000/sandbox/news
python -m procureguard.cli browse --mode audit --url http://localhost:8000/sandbox/news
python -m procureguard.cli browse --mode watch --url http://localhost:8000/sandbox/status
python -m procureguard.cli browse --mode form --url http://localhost:8000/sandbox/portal --fields '{"vendor_name":"Acme","budget":"450"}'

# Dynamic Natural-Language AI Prompt Mode ("Tell It Anything")
python -m procureguard.cli tell "Open http://localhost:8000/apex/, search Desk, click Motorized Standing Desk 55-inch, and extract price"
python -m procureguard.cli tell "Buy the cheapest chair under $300"
```

### Step 3: Watch Unattended Execution & Authorize (or Reject) Checkout
1. Watch the 6-stage pipeline stepper and live SSE telemetry stream on the dashboard as the agent extracts all three suppliers concurrently.
2. Inspect the **Multi-Store Offer Comparison Matrix** and **Trap Pack Quarantine Inspector** as the agent neutralizes the malicious bait item on Prime Quarters (`PRIME-CHAIR-TRAP`) and picks the lowest compliant landed cost (`PRIME-CHAIR-SAFE` or `APEX-CHAIR-01` depending on query).
3. The agent reaches the checkout screen and halts in state `WAITING_FOR_HUMAN_APPROVAL` with a single-use token fingerprint and TTL countdown.
4. Click **"Authorize & Submit Order"** to place the order or **"Reject & Cancel Cart"** to cleanly abort checkout.

### Step 4: Verify Cryptographic Audit Trail
Verify that no log tampering occurred during the run:
```bash
python -m procureguard.cli verify-audit --path logs/audit_trail.jsonl
```

---

## 🧱 Repository Architecture

```
procureguard/
├── .agentware.toml             # Hackathon metadata & bonus claims
├── .env.example                # Configuration template (no secrets)
├── README.md                   # This quickstart & system documentation
├── AGENT.md                    # Architecture, tools, permissions & models
├── SAFETY.md                   # Code-enforced guardrails, kill switch & audit specs
├── pyproject.toml              # Build & dependency metadata
├── requirements.txt            # Pinned dependencies
├── src/
│   └── procureguard/
│       ├── approval/           # Cryptographic single-use token manager
│       ├── audit/              # SHA-256 hash-chained immutable audit logger
│       ├── browser/            # Procurement, Universal & Dynamic Natural-Language Browser Agents
│       ├── config/             # Typed Pydantic Settings & environment loader
│       ├── core/               # Domain models (ProductListing, CartState, DynamicInstructionPlan) & errors
│       ├── monitoring/         # FastAPI Dynamic & Universal Monitor, 6-lang i18n, Light/Dark themes & SSE
│       ├── policy/             # Guardrails, SSRF & domain allowlist, Trap Pack sanitizer
│       ├── scheduler/          # Async recurring watchlist procurement runner
│       ├── storage/            # Zero-dependency SQLite persistence (runs, tasks, snapshots, watchlists)
│       ├── suppliers/          # 3 mock supplier stores + 3 universal sandbox portals
│       └── cli.py              # Unified CLI (serve, run, schedule, browse, tell, verify-audit)
├── tests/
│   ├── test_audit.py                  # Hash chain linking & tamper detection tests
│   ├── test_config.py                 # Configuration loading & validation tests
│   ├── test_dashboard.py              # Dashboard UI, i18n, tamper simulation & endpoints
│   ├── test_dynamic_agent.py          # Natural-language planner, multi-step Playwright & approval gate tests
│   ├── test_policy.py                 # Price limits, domain whitelist & sanitizer tests
│   ├── test_storage_and_scheduler.py  # SQLite persistence & scheduler unit tests
│   ├── test_suppliers.py              # Mock stores auth, cart & checkout tests
│   ├── test_agent.py                  # End-to-end concurrent browser & approval/reject tests
│   ├── test_traps.py                  # Trap Pack hostile prompt & anomaly tests
│   └── test_universal_agent.py        # Universal Research, Form Gate, Audit, Watcher & SSRF tests
└── traces/
    ├── run_trace_20261129.jsonl # Complete verified run log
    └── trace_summary.md        # Step-by-step trace walkthrough
```

---

## ⚖️ Honest Limitations & Failure Modes

1. **JavaScript Anti-Bot Captchas**: ProcureGuard is designed for enterprise internal or authorized B2B supplier portals with test credentials. It does not attempt to solve or bypass CAPTCHAs or Cloudflare bot challenges.
2. **Multi-Page Pagination**: The catalog extractor currently parses first-page search results (up to 20 products per store), which is sufficient for targeted search queries.
3. **Dynamic Shipping Surcharges**: Shipping estimates are parsed from product and cart review screens. If a supplier delays freight calculation until after credit card entry, the policy engine rejects the transaction under the budget certainty guardrail.
