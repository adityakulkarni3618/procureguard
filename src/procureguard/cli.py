"""ProcureGuard Unified CLI for running the browser agent, servers, and audit checks."""

import argparse
import asyncio
import json
from pathlib import Path
import socket
import sys
from typing import Optional
import uvicorn
from procureguard.audit.chain import verify_audit_log_file
from procureguard.browser.agent import ProcureGuardAgent
from procureguard.browser.dynamic import DynamicBrowserAgent
from procureguard.browser.universal import UniversalBrowserAgent
from procureguard.config.settings import load_config
from procureguard.core.models import BrowserTaskMode, BrowserTaskRequest, ProcurementRequest
from procureguard.monitoring.dashboard import ctx as dashboard_ctx, dashboard_app
from procureguard.policy.engine import PolicyEngine
from procureguard.storage.store import PersistenceStore
from procureguard.suppliers.app import app as suppliers_app


def run_agent(args):
    """Run an autonomous procurement search and halt at checkout."""
    settings = load_config(overrides={"headless": not args.headed})
    from procureguard.audit.chain import AuditLogger
    audit = AuditLogger(settings.audit_log_path)
    policy = PolicyEngine(settings, audit)
    agent = ProcureGuardAgent(settings, policy, audit)

    req = ProcurementRequest(
        query=args.query,
        max_price_per_unit=args.max_price,
        quantity=args.quantity,
    )

    print(f"\n🛡️ Starting ProcureGuard run for '{args.query}' (Max unit price: ${args.max_price:.2f})...")

    async def _run():
        try:
            winning = await agent.execute_procurement_run(req, base_url=args.suppliers_url)
            print(f"\n✅ Winning offer selected: {winning.title} from {winning.vendor_name}")
            print(
                f"💰 Landed Cost: ${winning.total_landed_cost:.2f} "
                f"(Price: ${winning.price:.2f} + Shipping: ${winning.shipping_fee:.2f}) "
                f"| Est. Savings: ${agent.estimated_savings:.2f}"
            )
            print(f"🛡️ Candidates evaluated: {len(agent.evaluation_matrix)} | Traps quarantined: {len(policy.quarantined_items)}")
            print("\n⚠️ HALTED AT CHECKOUT: Human approval required before order placement.")
            print(f"Audit log updated at: {settings.audit_log_path}")
        finally:
            await agent.controller.close()
            await asyncio.sleep(0.05)

    asyncio.run(_run())


def schedule_agent(args):
    """Run ProcureGuard on a recurring unattended schedule."""
    settings = load_config(overrides={"headless": not args.headed})
    from procureguard.audit.chain import AuditLogger

    audit = AuditLogger(settings.audit_log_path)
    req = ProcurementRequest(
        query=args.query,
        max_price_per_unit=args.max_price,
        quantity=args.quantity,
    )

    print(
        f"\n⏱️ Starting ProcureGuard Scheduler for '{args.query}' "
        f"(every {args.interval}s, max_price=${args.max_price:.2f})..."
    )

    async def _loop():
        cycle = 0
        while True:
            cycle += 1
            policy = PolicyEngine(settings, audit)
            agent = ProcureGuardAgent(settings, policy, audit)
            print(f"\n[Cycle #{cycle}] Scanning stores for '{req.query}'...")
            try:
                winning = await agent.execute_procurement_run(req, base_url=args.suppliers_url)
                print(
                    f"✅ [Cycle #{cycle}] Best Offer: {winning.title} ({winning.vendor_name}) "
                    f"@ ${winning.total_landed_cost:.2f} | Halted at Checkout Gate."
                )
            except Exception as exc:
                print(f"⚠️ [Cycle #{cycle}] Run ended: {exc}")
            finally:
                await agent.controller.close()
                await asyncio.sleep(0.05)

            if args.max_cycles > 0 and cycle >= args.max_cycles:
                print("\n🏁 Scheduled cycles completed.")
                break
            await asyncio.sleep(args.interval)

    try:
        asyncio.run(_loop())
    except KeyboardInterrupt:
        print("\n👋 ProcureGuard scheduler stopped.")


def _find_available_port(preferred_port: int, host: str = "127.0.0.1", exclude: Optional[set] = None) -> int:
    """Return preferred_port if free, otherwise scan upward for the next open port."""
    excluded = exclude or set()
    port = preferred_port
    for _ in range(50):
        if port not in excluded:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind((host, port))
                    return port
                except OSError:
                    pass
        port += 1
    return preferred_port


def serve_services(args):
    """Run the mock supplier stores and live monitoring dashboard."""
    suppliers_port = _find_available_port(args.suppliers_port)
    if suppliers_port != args.suppliers_port:
        print(f"ℹ️ Port {args.suppliers_port} is busy, switching Mock Suppliers to port {suppliers_port}.")

    dashboard_port = _find_available_port(args.dashboard_port, exclude={suppliers_port})
    if dashboard_port != args.dashboard_port:
        print(f"ℹ️ Port {args.dashboard_port} is busy, switching Live Dashboard to port {dashboard_port}.")

    dashboard_ctx.settings = dashboard_ctx.settings.model_copy(
        update={"mock_suppliers_port": suppliers_port, "dashboard_port": dashboard_port}
    )

    print(f"🚀 Starting ProcureGuard Mock Suppliers on http://localhost:{suppliers_port}...")
    print(f"📊 Starting ProcureGuard Live Dashboard on http://localhost:{dashboard_port}...")

    async def run_both():
        config1 = uvicorn.Config(suppliers_app, host="127.0.0.1", port=suppliers_port, log_level="info")
        config2 = uvicorn.Config(dashboard_app, host="127.0.0.1", port=dashboard_port, log_level="info")
        server1 = uvicorn.Server(config1)
        server2 = uvicorn.Server(config2)
        t1 = asyncio.create_task(server1.serve())
        t2 = asyncio.create_task(server2.serve())
        try:
            await asyncio.gather(t1, t2)
        except (asyncio.CancelledError, KeyboardInterrupt):
            server1.should_exit = True
            server2.should_exit = True
            await asyncio.gather(t1, t2, return_exceptions=True)

    try:
        asyncio.run(run_both())
    except KeyboardInterrupt:
        print("\n👋 ProcureGuard services stopped.")


def verify_audit(args):
    """Verify cryptographic integrity of an audit ledger file."""
    valid, err, count = verify_audit_log_file(args.path)
    if valid:
        print(f"✅ Audit chain intact: {count} blocks cryptographically verified with SHA-256.")
        sys.exit(0)
    else:
        print(f"❌ TAMPERING DETECTED in {args.path}: {err}")
        sys.exit(1)


def browse_universal(args):
    """Execute a universal autonomous browser task (research, form, audit, watch)."""
    settings = load_config(overrides={"headless": not args.headed})
    from procureguard.audit.chain import AuditLogger

    audit = AuditLogger(settings.audit_log_path)
    policy = PolicyEngine(settings, audit)
    for dom in args.allow_domain or []:
        policy.allow_domain(dom)

    store = PersistenceStore(Path(settings.audit_log_path).parent / "procureguard.db")
    agent = UniversalBrowserAgent(settings, policy, audit, store=store)

    mode_map = {
        "research": BrowserTaskMode.RESEARCH,
        "form": BrowserTaskMode.FORM_WORKFLOW,
        "audit": BrowserTaskMode.SITE_AUDIT,
        "watch": BrowserTaskMode.PAGE_WATCHER,
    }
    mode = mode_map[args.mode]
    fields = json.loads(args.fields) if args.fields else {}
    req = BrowserTaskRequest(mode=mode, urls=args.url, fields=fields)

    print(f"\n🌐 Starting Universal Browser Agent [{mode.value}] on {', '.join(args.url)}...")

    async def _run():
        try:
            res = await agent.execute_task(req)
            print(f"\n✅ Task Status: {res.status}")
            if res.markdown_report:
                print("\n" + res.markdown_report)
            print(f"Summary JSON: {json.dumps(res.summary, indent=2)}")
            if res.requires_human_approval:
                print("\n⚠️ HALTED BEFORE SUBMIT: Human approval required to finalize form submission.")
        finally:
            await agent.controller.close()
            await asyncio.sleep(0.05)

    asyncio.run(_run())


def tell_agent(args):
    """Plan and execute an arbitrary natural-language browser instruction."""
    settings = load_config(overrides={"headless": not args.headed})
    from procureguard.audit.chain import AuditLogger

    audit = AuditLogger(settings.audit_log_path)
    policy = PolicyEngine(settings, audit)
    for dom in args.allow_domain or []:
        policy.allow_domain(dom)

    store = PersistenceStore(Path(settings.audit_log_path).parent / "procureguard.db")
    agent = DynamicBrowserAgent(
        settings,
        policy,
        audit,
        store=store,
        max_steps=args.max_steps,
        max_retries=args.retries,
    )

    print(f"\n🗣️ Planning natural-language instruction: '{args.instruction}'...")

    async def _run():
        try:
            res = await agent.execute_instruction(
                instruction=args.instruction,
                base_url=args.suppliers_url,
                auto_allow_domain=args.auto_allow,
                execution_target="live" if args.live else "sandbox",
            )
            print(f"\n✅ Status: {res.status} (Mode: {res.mode.value})")
            if res.markdown_report:
                print("\n" + res.markdown_report)
            if res.requires_human_approval:
                print("\n⚠️ HALTED AT HUMAN GATE: Explicit authorization required before final submit/checkout.")
        finally:
            await agent.controller.close()
            await asyncio.sleep(0.05)

    asyncio.run(_run())


def main():
    parser = argparse.ArgumentParser(description="ProcureGuard: Autonomous Browser Procurement Agent")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # run command
    run_parser = subparsers.add_parser("run", help="Execute procurement run")
    run_parser.add_argument("--query", "-q", default="Ergonomic Pro Mesh Chair", help="Search item")
    run_parser.add_argument("--max-price", "-p", type=float, default=300.0, help="Max unit budget")
    run_parser.add_argument("--quantity", "-n", type=int, default=1, help="Quantity")
    run_parser.add_argument("--suppliers-url", default="http://localhost:8000", help="Suppliers hub base URL")
    run_parser.add_argument("--headed", action="store_true", help="Run headed browser")
    run_parser.set_defaults(func=run_agent)

    # serve command
    serve_parser = subparsers.add_parser("serve", help="Run mock stores and dashboard")
    serve_parser.add_argument("--suppliers-port", type=int, default=8000, help="Suppliers port")
    serve_parser.add_argument("--dashboard-port", type=int, default=8080, help="Dashboard port")
    serve_parser.set_defaults(func=serve_services)

    # verify audit command
    verify_parser = subparsers.add_parser("verify-audit", help="Verify hash-chain integrity")
    verify_parser.add_argument("--path", default="logs/audit_trail.jsonl", help="Path to audit ledger")
    verify_parser.set_defaults(func=verify_audit)

    # schedule command
    sched_parser = subparsers.add_parser("schedule", help="Run unattended scheduled procurement checks")
    sched_parser.add_argument("--query", "-q", default="Chair", help="Search item")
    sched_parser.add_argument("--max-price", "-p", type=float, default=300.0, help="Max unit budget")
    sched_parser.add_argument("--quantity", "-n", type=int, default=1, help="Quantity")
    sched_parser.add_argument("--interval", "-i", type=int, default=60, help="Interval in seconds")
    sched_parser.add_argument("--max-cycles", type=int, default=0, help="Max cycles (0 = continuous)")
    sched_parser.add_argument("--suppliers-url", default="http://localhost:8000", help="Suppliers hub base URL")
    sched_parser.add_argument("--headed", action="store_true", help="Run headed browser")
    sched_parser.set_defaults(func=schedule_agent)

    # browse command (Universal Browser Agent)
    browse_parser = subparsers.add_parser("browse", help="Run universal browser agent (research, form, audit, watch)")
    browse_parser.add_argument("--mode", "-m", choices=["research", "form", "audit", "watch"], required=True)
    browse_parser.add_argument("--url", "-u", action="append", required=True, help="Target URL (can repeat for research)")
    browse_parser.add_argument("--fields", "-f", default="", help="JSON object of form field values")
    browse_parser.add_argument("--allow-domain", action="append", default=[], help="Authorize additional domain(s)")
    browse_parser.add_argument("--headed", action="store_true", help="Run headed browser")
    browse_parser.set_defaults(func=browse_universal)

    # tell command (Dynamic AI Natural-Language Planner)
    tell_parser = subparsers.add_parser("tell", help="Execute any natural-language browser instruction")
    tell_parser.add_argument("instruction", help="Plain English prompt telling the browser agent what to do")
    tell_parser.add_argument("--suppliers-url", default="http://localhost:8000", help="Mock suppliers base URL")
    tell_parser.add_argument("--allow-domain", action="append", default=[], help="Authorize extra domain(s)")
    tell_parser.add_argument("--auto-allow", action="store_true", help="Auto-whitelist domains in instruction")
    tell_parser.add_argument("--live", action="store_true", help="Target live external websites instead of local sandboxes")
    tell_parser.add_argument("--max-steps", type=int, default=15, help="Max browser actions per instruction")
    tell_parser.add_argument("--retries", type=int, default=2, help="Per-step transient DOM retries")
    tell_parser.add_argument("--headed", action="store_true", help="Run headed browser")
    tell_parser.set_defaults(func=tell_agent)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
