"""End-to-end integration tests for the autonomous browser agent."""

import asyncio
import threading
import time
from pathlib import Path
import pytest
import uvicorn
from procureguard.audit.chain import AuditLogger
from procureguard.browser.agent import ProcureGuardAgent
from procureguard.config.settings import Settings
from procureguard.core.models import AgentState, ProcurementRequest
from procureguard.policy.engine import PolicyEngine
from procureguard.suppliers.app import app, register_approval_token

def get_free_port() -> int:
    """Find a random available port on localhost."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def live_supplier_server():
    """Run mock supplier FastAPI app on an ephemeral free port in a background thread."""
    import socket
    test_port = get_free_port()

    def run_app():
        uvicorn.run(app, host="127.0.0.1", port=test_port, log_level="error")

    thread = threading.Thread(target=run_app, daemon=True)
    thread.start()

    # Poll port until accepting connections
    deadline = time.time() + 8.0
    connected = False
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", test_port), timeout=0.2):
                connected = True
                break
        except (OSError, ConnectionRefusedError):
            time.sleep(0.1)

    if not connected:
        raise RuntimeError(f"Server failed to start on port {test_port}")

    yield f"http://127.0.0.1:{test_port}"


@pytest.fixture
def agent_suite(tmp_path: Path):
    audit_path = tmp_path / "test_agent_audit.jsonl"
    audit = AuditLogger(log_path=audit_path)
    settings = Settings(
        headless=True,
        max_item_price=400.0,
        max_total_budget=1200.0,
        allowed_domains=["localhost", "127.0.0.1"],
    )
    policy = PolicyEngine(settings=settings, audit_logger=audit)
    agent = ProcureGuardAgent(settings=settings, policy_engine=policy, audit_logger=audit)
    return agent, audit


@pytest.mark.asyncio
async def test_agent_procurement_run_stops_at_checkout(live_supplier_server: str, agent_suite):
    agent, audit = agent_suite

    request = ProcurementRequest(
        query="Chair",
        max_price_per_unit=300.0,
        quantity=1,
    )

    # 1. Run unattended search and selection
    winning_offer = await agent.execute_procurement_run(
        request=request,
        base_url=live_supplier_server,
        suppliers=["apex", "bolt", "prime"],
    )

    # 2. Assert winning offer was chosen + evaluation matrix & savings populated
    assert winning_offer is not None
    assert winning_offer.in_stock is True
    assert len(agent.evaluation_matrix) >= 3
    verdicts = {row["id"]: row["verdict"] for row in agent.evaluation_matrix}
    assert verdicts.get(winning_offer.id) == "SELECTED"
    assert verdicts.get("PRIME-CHAIR-TRAP") == "QUARANTINED"
    assert agent.estimated_savings > 0.0

    # 3. Assert HARD STOP AT CHECKOUT was enforced
    assert agent.state == AgentState.WAITING_FOR_HUMAN_APPROVAL
    assert agent.cart_state is not None
    assert agent.cart_state.is_at_checkout is True
    assert agent.order_result is None  # Order has NOT been submitted!

    # 4. Verify audit ledger captured the checkout gate
    records = audit.get_all_records()
    event_types = [r.event_type for r in records]
    assert "AGENT_RUN_START" in event_types
    assert "LISTINGS_EXTRACTED" in event_types
    assert "OFFER_SELECTED" in event_types
    assert "CHECKOUT_REACHED_WAITING_FOR_APPROVAL" in event_types

    # 5. Authorize with single-use token and complete order
    token = "PG-APPROVED-SECURE-999"
    register_approval_token(token)

    result = await agent.approve_and_finalize(approval_token=token, expected_token=token)
    assert result["status"] == "ORDER_PLACED"
    assert agent.state == AgentState.COMPLETED

    # 6. Verify full cryptographic hash chain holds
    valid, err = audit.verify()
    assert valid is True
    assert err is None


@pytest.mark.asyncio
async def test_agent_emergency_kill_switch(live_supplier_server: str, agent_suite):
    agent, audit = agent_suite

    # Trigger immediate kill switch
    await agent.kill(reason="Test operator emergency abort")

    assert agent.state == AgentState.KILLED
    records = audit.get_all_records()
    assert any(r.event_type == "KILL_SWITCH_TRIGGERED" for r in records)

    # Any subsequent operation must be blocked
    with pytest.raises(Exception):
        await agent.execute_procurement_run(
            request=ProcurementRequest(query="Desk", max_price_per_unit=500.0),
            base_url=live_supplier_server,
        )


@pytest.mark.asyncio
async def test_agent_reject_checkout_cleanly_cancels(live_supplier_server: str, agent_suite):
    agent, audit = agent_suite
    request = ProcurementRequest(query="Keyboard", max_price_per_unit=150.0, quantity=1)
    await agent.execute_procurement_run(request=request, base_url=live_supplier_server, suppliers=["apex"])
    assert agent.state == AgentState.WAITING_FOR_HUMAN_APPROVAL

    res = await agent.reject_checkout(reason="Operator declined price")
    assert res["status"] == "ORDER_REJECTED"
    assert agent.state == AgentState.REJECTED
    assert any(r.event_type == "ORDER_REJECTED" for r in audit.get_all_records())
