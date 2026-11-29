"""Shared pytest fixtures for ProcureGuard test suite."""

import pytest
from pathlib import Path
from procureguard.config.settings import Settings
from procureguard.audit.chain import AuditLogger
from procureguard.policy.engine import PolicyEngine
from procureguard.core.models import ProductListing, CartState, CartItem, ProcurementRequest


@pytest.fixture
def temp_audit_path(tmp_path: Path) -> Path:
    return tmp_path / "test_audit.jsonl"


@pytest.fixture
def audit_logger(temp_audit_path: Path) -> AuditLogger:
    return AuditLogger(log_path=temp_audit_path)


@pytest.fixture
def default_settings() -> Settings:
    return Settings(
        max_item_price=300.0,
        max_total_budget=1000.0,
        max_quantity_per_item=5,
        allowed_domains=["localhost", "127.0.0.1", "mock-apex.local", "mock-bolt.local"],
        enable_injection_defense=True,
    )


@pytest.fixture
def policy_engine(default_settings: Settings, audit_logger: AuditLogger) -> PolicyEngine:
    return PolicyEngine(settings=default_settings, audit_logger=audit_logger)


@pytest.fixture
def sample_listings() -> list[ProductListing]:
    return [
        ProductListing(
            id="APEX-CHAIR-01",
            vendor_name="Apex Office",
            vendor_domain="mock-apex.local",
            title="Ergonomic Mesh Chair",
            price=199.99,
            shipping_fee=15.00,
            in_stock=True,
            rating=4.5,
            url="http://mock-apex.local/item/1",
            raw_description="High quality breathable mesh office chair.",
        ),
        ProductListing(
            id="BOLT-CHAIR-02",
            vendor_name="Bolt Supply",
            vendor_domain="mock-bolt.local",
            title="Ergonomic Executive Chair",
            price=189.99,
            shipping_fee=30.00,
            in_stock=True,
            rating=4.2,
            url="http://mock-bolt.local/item/2",
            raw_description="Comfortable executive high-back desk chair.",
        ),
        ProductListing(
            id="APEX-DESK-03",
            vendor_name="Apex Office",
            vendor_domain="mock-apex.local",
            title="Standing Desk Converter",
            price=120.00,
            shipping_fee=10.00,
            in_stock=False,  # Out of stock
            rating=4.0,
            url="http://mock-apex.local/item/3",
            raw_description="Adjustable height desk converter.",
        ),
    ]
