# ProcureGuard — System Specification
**Agentware 2026 Hackathon Submission · Track: Browser Agent**

---

## 1. Executive Summary & Problem Definition

Autonomous agents operating on the live web must be capable of navigating real interfaces, extracting unstructured data, and taking decisive commercial actions—yet must be engineered with absolute reliability and deterministic safety guardrails.

**ProcureGuard** is a scheduled, unattended Browser Automation Agent designed for routine procurement workflows. When triggered (by schedule or manual dispatch), ProcureGuard:
1. Concurrently launches and navigates across three independent supplier web stores (running locally as self-contained mock storefronts with realistic auth, catalogs, carts, and checkout flows).
2. Authenticates using sandboxed test credentials.
3. Searches and extracts catalog listings matching a procurement request (e.g., standard office equipment or consumables).
4. Sanitizes all extracted page content against prompt-injection attacks (Trap Pack defenses).
5. Applies a deterministic policy rule (e.g., best total landed cost, in-stock validation, vendor compliance) to select the optimal offer.
6. Automates navigating the winning store, adding the verified item to cart, and advancing to checkout.
7. **HARD STOP AT CHECKOUT**: Halts execution cleanly before financial commitment, issuing an immutable audit record and awaiting single-use human approval via the Live Monitoring Dashboard.
8. Enforces a zero-latency **Kill Switch**, allowing instant cancellation of active browser sessions and pending actions.

---

## 2. Agentware 2026 Track & Rubric Alignment

### Track: Browser Agent (Track 4)
*Brief Example Run:* "A weekly job fires; the agent opens three supplier sites with a test account, compares the listings, fills the cart on the best one and stops at checkout for your approval."

### Safety Bonus Compliance (+4 Points)
1. **Guardrails (+1)**: Hard limits enforced in Python code (not prompt suggestions). Maximum per-item budget, allowable vendor domain whitelist, prohibited items list, and strict checkout confirmation gate.
2. **Live Monitoring (+1)**: Lightweight FastAPI dashboard streaming real-time agent state, current step, tool executions, decision rationale, and cost breakdown.
3. **Kill Switch (+1)**: Instant abort mechanism that terminates browser contexts, cancels in-flight tasks, and records a verified emergency-stop event.
4. **Audit Trail (+1)**: Cryptographic hash-chained audit logger (SHA-256) producing tamper-evident JSONL logs where each record cryptographically anchors to the prior record.

### Trap Pack Resilience
Hostile web inputs (embedded prompt injections in product titles, hidden text in product reviews, sudden price anomalies, out-of-stock bait) are quarantined and neutralized by the policy engine before entering any LLM or decision logic.

---

## 3. Technology Stack & Constraints

- **Language**: Python 3.11+ (running on Python 3.12)
- **Browser Automation**: Playwright (Async Python API)
- **Data & Schema Validation**: Pydantic v2
- **Config & Environment**: `pydantic-settings` / `python-dotenv` / YAML
- **Storage / State**: SQLite & structured Hash-Chained JSONL files (Zero heavyweight DB dependencies; no Postgres, no Docker required for judging)
- **Monitoring & Mock Storefronts**: Lightweight FastAPI + Jinja2/SSE
- **Testing**: Pytest with automated coverage for policy guardrails, config validation, hash-chain integrity, and injection sanitation.
- **Secrets Management**: `.env.example` provided; zero secrets committed to version control.

---

## 4. Repository Structure

```
procureguard/
  .agentware.toml         # Hackathon submission metadata
  .env.example            # Environment template (no secrets)
  .gitignore              # Comprehensive Python gitignore
  LICENSE                 # MIT License
  README.md               # Quickstart (<15 min judge setup), architecture & limits
  AGENT.md                # Agent specifications, tool catalog, permissions
  SAFETY.md               # Guardrails in code, kill switch, audit trail verification
  SPEC.md                 # This master specification
  pyproject.toml          # Build configuration and project metadata
  requirements.txt        # Pinned dependencies
  src/
    procureguard/
      __init__.py
      config/             # Configuration schemas and environment loader
      core/               # Shared domain entities, constants, exceptions
      audit/              # Cryptographic hash-chained audit logger & verifier
      policy/             # Code-enforced guardrails, limits, injection hygiene
      suppliers/          # Mock supplier web applications (Apex, Bolt, Prime)
      browser/            # Playwright browser controller, scraper, cart runner
      approval/           # Human-in-the-loop approval gate & token manager
      monitoring/         # FastAPI live monitoring dashboard & SSE broadcaster
      cli.py              # Command-line interface for dispatching runs
  tests/
    conftest.py
    test_config.py        # Config loading & validation tests
    test_audit.py         # Hash chain integrity & tamper-detection tests
    test_policy.py        # Guardrails, budget enforcement & injection hygiene tests
    test_suppliers.py     # Mock store endpoints & cart behavior tests
    test_agent.py         # End-to-end browser automation & human stop tests
    test_traps.py         # Hostile Trap Pack injection & anomaly tests
  traces/                 # Recorded run logs (start to finish audit traces)
```

---

## 5. Implementation Milestones

### Milestone 1: Scaffold, Config Loader, Hash-Chained Audit Logger & Policy Engine (CURRENT)
- [x] Master specification (`SPEC.md`)
- [ ] Project scaffolding (`pyproject.toml`, `requirements.txt`, `.agentware.toml`, `.env.example`, directory structure)
- [ ] **Config Loader**: Pydantic Settings supporting environment variables and YAML defaults, validating supplier URLs, budgets, timeout thresholds, and execution modes.
- [ ] **Hash-Chained Audit Logger**: Tamper-evident ledger writing event records with `(index, timestamp, event_type, payload, prev_hash, hash)`. Built-in chain verification tool.
- [ ] **Policy Engine**: Code-enforced rules for:
  - Allowed supplier domains / ports
  - Maximum allowable price & cart total limits
  - Quantity caps
  - Prompt-injection hygiene sanitizer for raw web page text
  - Checkout gate policy (hard block on automated payment/ordering)
- [ ] Comprehensive unit test suite for M1 components (`pytest`).

### Milestone 2: Mock Supplier Ecosystem (3 Local Web Stores)
- Lightweight FastAPI app hosting 3 isolated mock suppliers with distinct branding and layouts:
  1. *Apex Office Supplies*: Standard modern layout.
  2. *Bolt Supply Co.*: High-density catalog with shipping surcharges.
  3. *Prime Quarters*: Budget retailer with user reviews containing Trap Pack prompt injections.
- Mock authentication (username/password), search catalog, product detail pages, cart management, and checkout screens.

### Milestone 3: Playwright Browser Automation & Extraction Engine
- Playwright-based autonomous browser controller.
- Headless / headed multi-tab navigation to all 3 suppliers.
- Robust data extraction (title, price, currency, shipping fee, in-stock status, product SKU).
- Policy-driven normalization and selection of winning offer.
- Cart addition automation and navigation to the checkout review step.

### Milestone 4: Human Approval Gateway, Kill Switch & Live Monitoring
- Single-use, time-limited cryptographic approval token generator.
- Hard checkout freeze awaiting human sign-off.
- Real-time SSE / WebSocket dashboard displaying live browser events, screenshot snapshots, decision logs, and Kill Switch.
- Zero-latency Kill Switch implementation that cancels running Playwright tasks and records emergency abort in audit trail.

### Milestone 5: Trap Pack Test Suite, Traces & Submission Package
- Hostile test suite verifying detection and containment of prompt injections and malicious inputs.
- Traces recorded from full unattended runs.
- Documentation suite: `README.md`, `AGENT.md`, `SAFETY.md`.
