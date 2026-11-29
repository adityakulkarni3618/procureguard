"""Unit tests for the Human Approval Gateway and Live Monitoring Dashboard."""

import pytest
from starlette.testclient import TestClient
from procureguard.approval.token_manager import TokenManager
from procureguard.monitoring.dashboard import dashboard_app, ctx


@pytest.fixture
def dash_client():
    return TestClient(dashboard_app)


def test_token_manager_single_use_lifecycle():
    manager = TokenManager(token_ttl_minutes=10)
    record = manager.issue_token(vendor_name="Apex Office", grand_total=214.99)
    assert record.token.startswith("PG-AUTH-")
    assert record.is_used is False

    # First consumption succeeds
    consumed = manager.validate_and_consume(record.token)
    assert consumed is not None
    assert consumed.is_used is True

    # Second consumption fails (single-use enforced!)
    second_attempt = manager.validate_and_consume(record.token)
    assert second_attempt is None


def test_dashboard_ui_and_telemetry_endpoints(dash_client: TestClient):
    # 1. Dashboard index
    res = dash_client.get("/")
    assert res.status_code == 200
    assert "ProcureGuard Live Safety Monitor" in res.text
    assert "EMERGENCY KILL SWITCH" in res.text

    # 2. Status endpoint
    status_res = dash_client.get("/api/status")
    assert status_res.status_code == 200
    data = status_res.json()
    assert "state" in data
    assert "is_killed" in data

    # 3. Audit trail endpoint
    audit_res = dash_client.get("/api/audit")
    assert audit_res.status_code == 200
    assert "records" in audit_res.json()

    # 4. Chain verification endpoint
    verify_res = dash_client.get("/api/verify")
    assert verify_res.status_code == 200
    v_data = verify_res.json()
    assert v_data["is_valid"] is True


def test_emergency_kill_endpoint(dash_client: TestClient):
    res = dash_client.post("/api/kill")
    assert res.status_code == 200
    assert res.json()["status"] == "KILLED"
    assert ctx.is_killed is True
