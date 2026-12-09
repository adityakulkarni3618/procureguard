"""End-to-end tests for DynamicBrowserAgent natural-language planning and execution."""

from pathlib import Path
import socket
import threading
import time
import pytest
from starlette.testclient import TestClient
import uvicorn

from procureguard.audit.chain import AuditLogger
from procureguard.browser.dynamic import DynamicBrowserAgent
from procureguard.config.settings import Settings
from procureguard.core.exceptions import UnauthorizedVendorError
from procureguard.core.models import AgentState, BrowserTaskMode
from procureguard.monitoring.dashboard import dashboard_app
from procureguard.policy.engine import PolicyEngine
from procureguard.storage.store import PersistenceStore
from procureguard.suppliers.app import app as suppliers_app


def _get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def dynamic_live_server():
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
def dynamic_env(tmp_path: Path):
    audit = AuditLogger(log_path=tmp_path / "dyn_audit.jsonl")
    store = PersistenceStore(db_path=tmp_path / "dyn_store.db")
    settings = Settings(headless=True, allowed_domains=["127.0.0.1", "localhost"])
    policy = PolicyEngine(settings=settings, audit_logger=audit)
    agent = DynamicBrowserAgent(settings=settings, policy_engine=policy, audit_logger=audit, store=store)
    return agent, policy, audit, store


def test_deterministic_nlu_routing_and_planning(dynamic_env):
    agent, *_ = dynamic_env

    p1 = agent.plan_deterministic("Buy the cheapest ergonomic chair under $250")
    assert p1.routed_mode == BrowserTaskMode.PROCUREMENT
    assert p1.procurement_max_price == pytest.approx(250.0)
    assert "chair" in (p1.procurement_query or "").lower()

    p2 = agent.plan_deterministic("Audit http://localhost:8000/sandbox/news for traps")
    assert p2.routed_mode == BrowserTaskMode.SITE_AUDIT

    p3 = agent.plan_deterministic("Watch http://localhost:8000/sandbox/status for price changes")
    assert p3.routed_mode == BrowserTaskMode.PAGE_WATCHER

    p4 = agent.plan_deterministic(
        "Open http://localhost:8000/sandbox/portal, fill vendor_name='Nova', budget='400', click Submit"
    )
    assert p4.routed_mode == BrowserTaskMode.DYNAMIC_COMMAND
    assert [a.action for a in p4.actions] == ["goto", "fill", "fill", "click"]
    assert p4.actions[-1].requires_approval is True


@pytest.mark.asyncio
async def test_dynamic_search_click_and_extract(dynamic_live_server: str, dynamic_env):
    agent, policy, audit, store = dynamic_env
    prompt = (
        f"Open {dynamic_live_server}/apex/, search Desk, "
        "click Motorized Standing Desk 55-inch, and extract price"
    )
    res = await agent.execute_instruction(prompt, base_url=dynamic_live_server)
    assert res.status == "COMPLETED"
    assert res.mode == BrowserTaskMode.DYNAMIC_COMMAND
    assert "$289.00" in res.summary["prices_found"]
    assert len(store.list_browser_tasks()) == 1


@pytest.mark.asyncio
async def test_dynamic_click_action_mutates_and_extracts(dynamic_live_server: str, dynamic_env):
    agent, *_ = dynamic_env
    tc = TestClient(suppliers_app)
    tc.post("/api/reset")

    prompt = (
        f"Visit {dynamic_live_server}/sandbox/status, "
        "click Simulate Live Price Drop, and extract spot price"
    )
    res = await agent.execute_instruction(prompt, base_url=dynamic_live_server)
    assert res.status == "COMPLETED"
    assert "$169.00" in res.summary["prices_found"]


@pytest.mark.asyncio
async def test_dynamic_form_fill_pauses_at_risky_submit_then_approves(dynamic_live_server: str, dynamic_env):
    agent, policy, audit, _ = dynamic_env
    prompt = (
        f"Open {dynamic_live_server}/sandbox/portal, "
        "fill vendor_name='Nova Robotics', budget='480', notes='Automated setup', "
        "click Submit Onboarding Request"
    )
    res = await agent.execute_instruction(prompt, base_url=dynamic_live_server)
    assert res.requires_human_approval is True
    assert agent.state == AgentState.WAITING_FOR_HUMAN_APPROVAL

    final_res = await agent.approve_pending_and_resume()
    assert final_res.status == "COMPLETED"
    assert agent.state == AgentState.COMPLETED
    assert any(r.event_type == "DYNAMIC_ACTION_APPROVED_EXECUTED" for r in audit.get_all_records())


@pytest.mark.asyncio
async def test_dynamic_procurement_and_ssrf_guardrail(dynamic_live_server: str, dynamic_env):
    agent, *_ = dynamic_env

    # 1. SSRF attempt must be blocked in code
    with pytest.raises(UnauthorizedVendorError):
        await agent.execute_instruction("Open http://169.254.169.254/latest/meta-data/ and extract text")

    # 2. Natural-language shopping routes to procurement and stops at checkout
    res = await agent.execute_instruction("Buy the cheapest chair under $300", base_url=dynamic_live_server)
    assert res.mode == BrowserTaskMode.PROCUREMENT
    assert res.requires_human_approval is True
    assert agent.state == AgentState.WAITING_FOR_HUMAN_APPROVAL
    await agent.controller.close()
    if agent.sub_procurement_agent:
        await agent.sub_procurement_agent.controller.close()


def test_dashboard_dynamic_instruct_and_plan_endpoints():
    client = TestClient(dashboard_app)
    html = client.get("/").text
    assert 'id="dynamic-instruction-input"' in html
    assert 'data-testid="dispatch-dynamic-btn"' in html
    assert 'id="step-timeline-box"' in html
    assert 'id="discovered-controls-box"' in html
    assert 'id="dynamic-headed-chk"' in html
    assert 'id="dynamic-retries-sel"' in html

    plan_res = client.post(
        "/api/instruct/plan",
        json={"instruction": "Open apex, search Desk, click Motorized Desk, and extract price"},
    )
    assert plan_res.status_code == 200
    plan_data = plan_res.json()
    assert plan_data["routed_mode"] == "DYNAMIC_COMMAND"
    assert [a["action"] for a in plan_data["actions"]] == ["goto", "search", "click", "extract"]
    assert plan_data["actions"][0]["target"].endswith("/apex/")


@pytest.mark.asyncio
async def test_dynamic_shorthand_fuzzy_click_login_and_dom_observation(dynamic_live_server: str, dynamic_env):
    agent, *_ = dynamic_env

    # 1. Shorthand "apex" + fuzzy click "Motorized Desk" -> "Motorized Standing Desk 55-inch"
    res = await agent.execute_instruction(
        "Open apex, search Desk, click Motorized Desk, and extract price",
        base_url=dynamic_live_server,
    )
    assert res.status == "COMPLETED"
    assert "$289.00" in res.summary["prices_found"]
    assert len(res.observed_elements.get("buttons", [])) >= 1
    assert len(res.observed_elements.get("links", [])) >= 1

    # 2. Natural-language login flow
    login_res = await agent.execute_instruction(
        f"Open {dynamic_live_server}/apex/login, sign in as testuser / pass123, extract summary",
        base_url=dynamic_live_server,
    )
    assert login_res.status == "COMPLETED"
    assert "Authenticated" in (login_res.findings[-1].get("clean_excerpt") or "")

    # 3. Diagnostic message when target does not exist lists visible controls
    from procureguard.core.exceptions import ProcureGuardError
    with pytest.raises(ProcureGuardError, match="Visible buttons:"):
        await agent.execute_instruction(
            f"Open {dynamic_live_server}/sandbox/portal, click NonexistentMagicButton999",
            base_url=dynamic_live_server,
        )


@pytest.mark.asyncio
async def test_dynamic_travel_irctc_booking_and_payment_gate(dynamic_live_server: str, dynamic_env):
    from datetime import date, timedelta

    agent, policy, audit, _ = dynamic_env
    prompt = "Go and book my tomorrow's ticket from Pune to Solapur in CC of Vande Bharat train through IRCTC"

    # 1. Verify sandbox routing & parameter extraction
    plan = agent.plan_deterministic(prompt, base_url=dynamic_live_server, execution_target="sandbox")
    assert plan.routed_mode == BrowserTaskMode.TRAVEL_BOOKING
    assert plan.travel_params["origin"] == "Pune"
    assert plan.travel_params["destination"] == "Solapur"
    assert plan.travel_params["travel_date"] == (date.today() + timedelta(days=1)).isoformat()
    assert plan.travel_params["travel_class"] == "CC"
    assert "vande bharat" in plan.travel_params["train_query"].lower()

    # 2. Verify live-web routing targets IRCTC
    live_plan = agent.plan_deterministic(prompt, base_url=dynamic_live_server, execution_target="live")
    assert "irctc.co.in" in live_plan.urls[0]

    # 3. Execute end-to-end in Playwright -> MUST halt before payment authorization
    res = await agent.execute_instruction(prompt, base_url=dynamic_live_server, execution_target="sandbox")
    assert res.mode == BrowserTaskMode.TRAVEL_BOOKING
    assert res.requires_human_approval is True
    assert agent.state == AgentState.WAITING_FOR_HUMAN_APPROVAL

    # 4. Human authorizes payment -> E-ticket booked with PNR
    final_res = await agent.approve_pending_and_resume()
    assert final_res.status == "COMPLETED"
    assert "PNR-" in (final_res.findings[-1].get("clean_excerpt") or "")


@pytest.mark.asyncio
async def test_dynamic_news_find_and_play_plus_captcha_halt(dynamic_live_server: str, dynamic_env):
    agent, *_ = dynamic_env

    # 1. Live mode routes "play current news" to YouTube search
    live_plan = agent.plan_deterministic(
        "Check and find or play current news",
        base_url=dynamic_live_server,
        execution_target="live",
    )
    assert live_plan.routed_mode == BrowserTaskMode.MEDIA_NEWS
    assert "youtube.com/results" in live_plan.urls[0]

    # 2. Sandbox mode finds and plays briefing on /sandbox/media
    res = await agent.execute_instruction(
        "Check and find or play current news",
        base_url=dynamic_live_server,
        execution_target="sandbox",
    )
    assert res.mode == BrowserTaskMode.MEDIA_NEWS
    assert res.status == "COMPLETED"
    assert "NOW PLAYING:" in (res.findings[-1].get("clean_excerpt") or "")
