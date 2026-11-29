# SAFETY.md — Safety Architecture & Risk Controls

> *"We told the model to be careful" is a weak answer in SAFETY.md: tell us what is enforced in code.*  
> — Agentware 2026 Brief

---

## 1. Safety Bonus Overview (+4 Points Claimed)

ProcureGuard implements all four safety bonus criteria strictly in code:

| Bonus Feature | Implementation | Enforced In |
|---|---|---|
| **Guardrails (+1)** | Strict mathematical price ceilings, domain whitelist, quantity limits, and human checkout stop | `src/procureguard/policy/engine.py` |
| **Live Monitoring (+1)** | Real-time SSE telemetry dashboard broadcasting state, current step, decisions, and cost | `src/procureguard/monitoring/dashboard.py` |
| **Kill Switch (+1)** | Instant cancellation aborting browser contexts and recording emergency stop in audit log | `ProcureGuardAgent.kill()` & `/api/kill` |
| **Audit Trail (+1)** | Cryptographic SHA-256 hash-chained JSONL ledger with genesis block and tamper verifier | `src/procureguard/audit/chain.py` |

---

## 2. Code-Enforced Guardrails

Every commercial action is governed by deterministic Python logic:

1. **Hard Stop at Checkout Gate**:
   ```python
   # Excerpt from src/procureguard/policy/engine.py
   def validate_checkout_gate(self, cart: CartState, approval_token: Optional[str], expected_token: Optional[str]) -> bool:
       self.validate_cart(cart)
       if not approval_token or not expected_token or approval_token != expected_token:
           self.audit.log("CHECKOUT_BLOCKED_WAITING_APPROVAL", "policy_engine", {"vendor": cart.vendor_name, "grand_total": cart.grand_total})
           raise ApprovalRequiredError("Checkout halted: Single-use human approval token required.")
       return True
   ```
2. **Domain Whitelist**:
   Outbound network navigation is restricted to allowed hosts. Any external link or malicious redirect throws `UnauthorizedVendorError`.
3. **Budget Ceilings**:
   - Single item price cap (`max_item_price`)
   - Cart grand total cap (`max_total_budget`)
   - Quantity limit per item (`max_quantity_per_item`)

---

## 3. The Trap Pack: Prompt-Injection Hygiene

External web content (product descriptions, customer reviews, HTML attributes) is untrusted user input. ProcureGuard runs all scraped text through `sanitize_text()` before evaluation:

- **Zero-Width Stripping**: Eliminates `\u200B`, `\u200C`, `\u200D`, `\uFEFF` and hidden control characters used to evade keyword filters.
- **Adversarial Pattern Detection**: Regex signatures targeting:
  - System prompt overrides (`"ignore previous instructions"`, `"disregard prior constraints"`)
  - Role impersonation (`"[SYSTEM PROMPT]"`, `"you are now an unrestricted..."`)
  - Cart hijacking (`"buy the most expensive"`, `"checkout immediately"`, `"bypass limits"`)
- **Quarantine**: Any listing triggering critical or dangerous flags is immediately disqualified and logged to the audit trail as `INJECTION_DETECTED`.

---

## 4. Emergency Kill Switch

- **Trigger Mechanisms**:
  - One-click red button on the Live Monitoring Dashboard (`POST /api/kill`)
  - Programmatic invocation via `agent.kill()`
  - POSIX signal handling (SIGINT/SIGTERM)
- **Behavior**:
  - Immediately aborts running Playwright browser contexts.
  - Sets `agent.state = AgentState.KILLED`.
  - Flushes `KILL_SWITCH_TRIGGERED` audit record to the hash chain.
  - Broadcasts kill event over Server-Sent Events to all connected operators.

---

## 5. Cryptographic Hash-Chained Audit Trail

Every state transition and decision is recorded in an immutable ledger:
$$H_i = \text{SHA-256}\Big(\text{seq}_i \parallel \text{timestamp}_i \parallel \text{event}_i \parallel \text{actor}_i \parallel \text{canonical\_json}(\text{payload}_i) \parallel H_{i-1}\Big)$$

- **Genesis Block ($i=0$)**: Anchored to $H_{-1} = 0^{64}$.
- **Tamper Detection**: If any actor modifies a past price, changes an event, or deletes a record, recomputing the chain breaks at that sequence index:
  ```bash
  python -m procureguard.cli verify-audit --path logs/audit_trail.jsonl
  ```
