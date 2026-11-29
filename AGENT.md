# AGENT.md — Agent Specifications & Tool Permissions

**Hackathon**: Agentware 2026  
**Track**: Track 4 · Browser Agent  
**Agent Name**: ProcureGuard  
**Runtime Architecture**: Python 3.11+, Playwright Async API, FastAPI  

---

## 1. Track & Role Definition

ProcureGuard is an autonomous **Browser Agent** built to automate routine commercial procurement across heterogeneous supplier web portals. It operates in an unattended loop from trigger to cart, and enforces a mandatory human approval gate before checkout submission.

---

## 2. Decision Logic & Model Stack

Rather than delegating financial commitments and rule enforcement to probabilistic LLM outputs, ProcureGuard combines **deterministic, code-enforced guardrails** with robust DOM automation:

- **Browser Automation Driver**: Playwright (Async Python API on Chromium) for headless multi-tab navigation, form submission, and DOM extraction.
- **Data Validation & Normalization**: Pydantic v2 schemas (`ProductListing`, `CartState`, `ProcurementRequest`).
- **Content Sanitization & Trap Pack Defense**: Regex-based syntactic sanitizer and zero-width unicode stripper screening untrusted page text before evaluation.
- **Offer Ranking & Evaluation**: Deterministic algorithmic policy:
  $$\text{Landed Cost} = \text{Unit Price} + \text{Estimated Shipping}$$
  Filters out-of-stock items, unwhitelisted domains, price ceiling breaches, and injection-flagged items. Ranks compliant candidates by lowest landed cost.

---

## 3. Tool Catalog & Capabilities

| Tool / Subsystem | Implementation | Permissions / Scoping |
|---|---|---|
| `BrowserController.start()` | Playwright Chromium | Launches sandboxed Chromium context with custom user-agent. |
| `BrowserController.new_page()` | Playwright Context | Creates isolated browser tabs for concurrent multi-store browsing. |
| `SupplierExtractor.extract_catalog_listings()` | CSS Selector Querying | Read-only DOM scraping of product cards, prices, stock tags, and descriptions. |
| `SupplierExtractor.extract_cart_state()` | CSS Selector Querying | Read-only DOM scraping of cart rows, subtotals, freight, and grand totals. |
| `PolicyEngine.validate_domain()` | URL / Host Parsing | Strict whitelist enforcement: blocks navigation to external or unauthorized hosts. |
| `PolicyEngine.validate_item_price()` | Numerical Comparison | Blocks items exceeding configured per-unit budget ceiling. |
| `PolicyEngine.validate_cart()` | Numerical Comparison | Blocks carts exceeding total budget or unit quantity caps. |
| `PolicyEngine.validate_checkout_gate()` | Token Verification | **Hard block**: Throws `ApprovalRequiredError` if single-use human token is absent. |
| `AuditLogger.log()` | Cryptographic SHA-256 | Append-only hash chaining of actions, decisions, and system events. |

---

## 4. Permission Scoping & Principle of Least Privilege

- **Network Scope**: Restricted to whitelisted domains configured in `PROCUREGUARD_ALLOWED_DOMAINS` (`localhost`, `127.0.0.1`, `mock-apex.local`, `mock-bolt.local`, `mock-prime.local`). Any link or redirect outside this scope triggers an immediate `UnauthorizedVendorError`.
- **Financial Scope**: Maximum single item price (`$500.00` default) and maximum total order budget (`$1500.00` default) enforced in code.
- **Execution Scope**: Autonomous execution terminates at `/checkout`. Order submission requires explicit operator interaction via the dashboard.
