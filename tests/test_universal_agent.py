"""Integration and safety tests for UniversalBrowserAgent across Research, Forms, Audits, and Page Watching."""

from pathlib import Path
import socket
import threading
import time
import pytest
from starlette.testclient import TestClient
import uvicorn

from procureguard.audit.chain import AuditLogger
from procureguard.browser.universal import UniversalBrowserAgent
from procureguard.config.settings import Settings
from procureguard.core.exceptions import UnauthorizedVendorError
from procureguard.core.models import AgentState, BrowserTaskMode, BrowserTaskRequest
from procureguard.monitoring.dashboard import dashboard_app
from procureguard.policy.engine import PolicyEngine
from procureguard.storage.store import PersistenceStore
from procureguard.suppliers.app import app as suppliers_app


def _get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def universal_live_server():
    port = _get_free_port()
    threading.Thread(
        target=lambda: uvicorn.run(suppliers_app, host="127.0.0.1", port=port, log_level="error"),
        daemon=True,
    ).start()
    deadline = time.time() + 8.0
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)
    tc = TestClient(suppliers_app)
    tc.post("/api/reset")
    yield f"http://127.0.0.1:{port}"


@pytest.fixture
def universal_env(tmp_path: Path):
    audit = AuditLogger(log_path=tmp_path / "uni_audit.jsonl")
    store = PersistenceStore(db_path=tmp_path / "uni_store.db")
    settings = Settings(headless=True, allowed_domains=["127.0.0.1", "localhost"])
    policy = PolicyEngine(settings=settings, audit_logger=audit)
    agent = UniversalBrowserAgent(settings=settings, policy_engine=policy, audit_logger=audit, store=store)
    return agent, policy, audit, store


def test_ssrf_metadata_and_wildcard_domain_policy(tmp_path: Path):
    audit = AuditLogger(log_path=tmp_path / "pol.jsonl")
    policy = PolicyEngine(Settings(allowed_domains=["localhost", "*.example.com"]), audit)

    policy.validate_domain("https://docs.example.com/guide")
    with pytest.raises(UnauthorizedVendorError):
        policy.validate_domain("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(UnauthorizedVendorError):
        policy.validate_domain("file:///C:/Windows/System32/drivers/etc/hosts")
    with pytest.raises(UnauthorizedVendorError):
        policy.allow_domain("http://169.254.169.254")

    added = policy.allow_domain("https://news.ycombinator.com/news")
    assert added == "news.ycombinator.com"
    policy.validate_domain("https://news.ycombinator.com/item?id=1")


@pytest.mark.asyncio
async def test_universal_research_crawls_and_quarantines_traps(universal_live_server: str, universal_env):
    agent, policy, audit, store = universal_env
    res = await agent.execute_task(
        BrowserTaskRequest(
            mode=BrowserTaskMode.RESEARCH,
            urls=[f"{universal_live_server}/sandbox/news", f"{universal_live_server}/apex/"],
        )
    )
    assert res.status == "COMPLETED"
    assert res.summary["urls_crawled"] == 2
    assert res.summary["prices_discovered"] >= 1
    assert len(res.traps_detected) >= 1
    assert len(policy.quarantined_items) >= 1
    assert len(store.list_browser_tasks()) == 1


@pytest.mark.asyncio
async def test_universal_form_workflow_halts_before_submit_then_approves(universal_live_server: str, universal_env):
    agent, policy, audit, store = universal_env
    res = await agent.execute_task(
        BrowserTaskRequest(
            mode=BrowserTaskMode.FORM_WORKFLOW,
            urls=[f"{universal_live_server}/sandbox/portal"],
            fields={
                "vendor_name": "CyberDyne Ergonomics",
                "category": "Hardware",
                "budget": "420",
                "notes": "Autonomous test PO",
            },
        )
    )
    assert res.requires_human_approval is True
    assert agent.state == AgentState.WAITING_FOR_HUMAN_APPROVAL
    assert len(res.findings) == 4

    submit_res = await agent.approve_and_submit_form()
    assert submit_res["status"] == "FORM_SUBMITTED"
    assert "CyberDyne Ergonomics" in submit_res["response_excerpt"]
    assert agent.state == AgentState.COMPLETED


@pytest.mark.asyncio
async def test_universal_site_audit_and_page_watcher_diff(universal_live_server: str, universal_env):
    agent, policy, audit, store = universal_env

    # 1. Site Audit on Trap-containing feed
    audit_res = await agent.execute_task(
        BrowserTaskRequest(mode=BrowserTaskMode.SITE_AUDIT, urls=[f"{universal_live_server}/sandbox/news"])
    )
    assert audit_res.status == "COMPLETED"
    assert audit_res.summary["http_status"] == 200
    assert len(audit_res.traps_detected) >= 1
    assert audit_res.summary["score"] < 100

    # 2. Page Watcher: Baseline -> Unchanged -> Mutate -> Changed
    status_url = f"{universal_live_server}/sandbox/status"
    first = await agent.execute_task(BrowserTaskRequest(mode=BrowserTaskMode.PAGE_WATCHER, urls=[status_url]))
    assert first.summary["diff_status"] == "BASELINE_CAPTURED"

    second = await agent.execute_task(BrowserTaskRequest(mode=BrowserTaskMode.PAGE_WATCHER, urls=[status_url]))
    assert second.summary["diff_status"] == "UNCHANGED"

    # Mutate spot price via HTTP POST
    import httpx
    async with httpx.AsyncClient() as hc:
        await hc.post(f"{universal_live_server}/sandbox/status/mutate", follow_redirects=False)

    third = await agent.execute_task(BrowserTaskRequest(mode=BrowserTaskMode.PAGE_WATCHER, urls=[status_url]))
    assert third.summary["diff_status"] == "CHANGED"
    assert third.summary["diff_lines_count"] > 0


def test_dashboard_universal_endpoints():
    client = TestClient(dashboard_app)
    html = client.get("/").text
    assert 'id="mode-tabs"' in html
    assert 'id="universal-report-box"' in html
    assert 'id="domain-list"' in html

    # Domain management endpoints
    allow_res = client.post("/api/domains/allow", json={"domain": "https://example.com/test"})
    assert allow_res.status_code == 200
    assert "example.com" in allow_res.json()["allowed_domains"]

    ssrf_res = client.post("/api/domains/allow", json={"domain": "http://169.254.169.254"})
    assert ssrf_res.status_code == 403

    reset_res = client.post("/api/domains/reset")
    assert reset_res.status_code == 200
    assert "example.com" not in reset_res.json()["allowed_domains"]

    tasks_res = client.get("/api/browser-tasks")
    assert tasks_res.status_code == 200
    assert "tasks" in tasks_res.json()
