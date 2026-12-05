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


def test_dashboard_themes_i18n_and_interactive_endpoints(dash_client: TestClient):
    # 1. Verify HTML includes theme switcher, language selector, and policy sliders
    html = dash_client.get("/").text
    assert '[data-theme="light"]' in html
    assert '[data-theme="dark"]' in html
    assert 'id="lang-select"' in html
    assert 'id="slider-price"' in html
    assert 'id="slider-budget"' in html
    assert 'id="quarantine-card"' in html
    assert 'id="pipeline-stepper"' in html
    assert 'id="matrix-body"' in html
    assert 'id="reject-btn"' in html

    # 2. Verify translations endpoint covers all 6 languages with consistent keys
    trans_res = dash_client.get("/api/translations")
    assert trans_res.status_code == 200
    translations = trans_res.json()
    expected_langs = {"en", "es", "hi", "de", "fr", "ja"}
    assert expected_langs.issubset(translations.keys())
    base_keys = set(translations["en"].keys())
    for lang in expected_langs:
        assert set(translations[lang].keys()) == base_keys

    # 3. Verify standby SVG screenshot endpoint
    shot_res = dash_client.get("/api/screenshot")
    assert shot_res.status_code == 200
    assert "PROCUREGUARD VIEWPORT STANDBY" in shot_res.text

    # 4. Verify quarantine inspector endpoint
    q_res = dash_client.get("/api/quarantine")
    assert q_res.status_code == 200
    assert "items" in q_res.json()

    # 5. Verify tamper simulation & restore cycle
    if len(ctx.audit.get_all_records()) < 2:
        ctx.audit.log("TEST_EVENT", "test_runner", {"ok": True})

    tamper_res = dash_client.post("/api/tamper")
    assert tamper_res.status_code == 200
    assert tamper_res.json()["status"] == "TAMPERED"

    verify_tampered = dash_client.get("/api/verify").json()
    assert verify_tampered["is_valid"] is False

    restore_res = dash_client.post("/api/restore")
    assert restore_res.status_code == 200
    assert restore_res.json()["status"] == "RESTORED"

    verify_clean = dash_client.get("/api/verify").json()
    assert verify_clean["is_valid"] is True

    # 6. Verify persistent runs, watchlist CRUD, scheduler toggle, reject guard, and audit export
    runs_res = dash_client.get("/api/runs")
    assert runs_res.status_code == 200
    assert "runs" in runs_res.json()

    wl_create = dash_client.post("/api/watchlist", json={"query": "Desk", "max_price": 350.0, "quantity": 1, "interval_seconds": 45})
    assert wl_create.status_code == 200
    wl_id = wl_create.json()["id"]

    wl_list = dash_client.get("/api/watchlist").json()
    assert any(item["id"] == wl_id for item in wl_list["items"])

    wl_del = dash_client.delete(f"/api/watchlist/{wl_id}")
    assert wl_del.status_code == 200

    export_res = dash_client.get("/api/audit/export")
    assert export_res.status_code == 200
    assert "GENESIS" in export_res.text

    reject_idle = dash_client.post("/api/reject", json={"reason": "No active checkout"})
    assert reject_idle.status_code == 400


def test_cli_find_available_port_fallback():
    import socket
    from procureguard.cli import _find_available_port

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        busy_port = occupied.getsockname()[1]
        fallback = _find_available_port(busy_port)
        assert fallback != busy_port
        assert fallback > busy_port
