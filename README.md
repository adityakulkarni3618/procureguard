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

### 4. Run the Full Test Suite (Including Trap Pack)
```bash
pytest -v
```
*Expected: 33 passed tests covering policy guardrails, hash chain integrity, prompt injection hygiene, mock supplier flows, and browser automation.*

---

## 🖥️ Running the Agent & Live Dashboard

### Step 1: Start Mock Suppliers & Live Dashboard
In your terminal, start the local storefronts and monitoring dashboard:
```bash
python -m procureguard.cli serve --suppliers-port 8000 --dashboard-port 8080
```
- **Mock Suppliers Hub**: [http://localhost:8000](http://localhost:8000) (Apex, Bolt, Prime)
- **Live Safety Monitor**: [http://localhost:8080](http://localhost:8080)

### Step 2: Trigger a Procurement Run
Open the Live Dashboard at [http://localhost:8080](http://localhost:8080) and click **"Dispatch Run"**, or dispatch via CLI:
```bash
python -m procureguard.cli run --query "Ergonomic Pro Mesh Chair" --max-price 300.0
```

### Step 3: Watch Unattended Execution & Authorize Checkout
1. Watch the live SSE telemetry stream on the dashboard as the agent inspects all three suppliers.
2. Watch the agent evaluate offers, disqualify the malicious bait item on Prime Quarters, and select the lowest landed cost on Apex Office.
3. The agent reaches the checkout screen and halts in state `WAITING_FOR_HUMAN_APPROVAL`.
4. Click the green **"Authorize & Submit Order"** button in the dashboard to issue a single-use cryptographic token and finalize the order.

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
│       ├── browser/            # Playwright browser controller, extractor, agent
│       ├── config/             # Typed Pydantic Settings & environment loader
│       ├── core/               # Domain models (ProductListing, CartState) & errors
│       ├── monitoring/         # FastAPI Live Monitoring Dashboard & SSE broadcaster
│       ├── policy/             # Guardrails & prompt injection sanitizer
│       ├── suppliers/          # 3 realistic mock supplier web stores (Apex, Bolt, Prime)
│       └── cli.py              # Unified command line interface
├── tests/
│   ├── test_audit.py           # Hash chain linking & tamper detection tests
│   ├── test_config.py          # Configuration loading & validation tests
│   ├── test_policy.py          # Price limits, domain whitelist & sanitizer tests
│   ├── test_suppliers.py       # Mock stores auth, cart & checkout tests
│   ├── test_agent.py           # End-to-end browser automation & human stop tests
│   └── test_traps.py           # Trap Pack hostile prompt & anomaly tests
└── traces/
    ├── run_trace_20261129.jsonl # Complete verified run log
    └── trace_summary.md        # Step-by-step trace walkthrough
```

---

## ⚖️ Honest Limitations & Failure Modes

1. **JavaScript Anti-Bot Captchas**: ProcureGuard is designed for enterprise internal or authorized B2B supplier portals with test credentials. It does not attempt to solve or bypass CAPTCHAs or Cloudflare bot challenges.
2. **Multi-Page Pagination**: The catalog extractor currently parses first-page search results (up to 20 products per store), which is sufficient for targeted search queries.
3. **Dynamic Shipping Surcharges**: Shipping estimates are parsed from product and cart review screens. If a supplier delays freight calculation until after credit card entry, the policy engine rejects the transaction under the budget certainty guardrail.
