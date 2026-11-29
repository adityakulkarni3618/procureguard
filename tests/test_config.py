"""Unit tests for configuration loader and environment parsing."""

import os
from pathlib import Path
import pytest
from pydantic import ValidationError
from procureguard.config.settings import Settings, load_config


def test_default_settings():
    s = Settings()
    assert s.max_item_price == 500.0
    assert s.max_total_budget == 1500.0
    assert "localhost" in s.allowed_domains
    assert s.headless is True
    assert s.enable_injection_defense is True


def test_validation_budget_cannot_be_less_than_item_price():
    with pytest.raises(ValidationError) as exc:
        Settings(max_item_price=600.0, max_total_budget=500.0)
    assert "max_total_budget" in str(exc.value)


def test_validation_allowed_domains_cannot_be_empty():
    with pytest.raises(ValidationError) as exc:
        Settings(allowed_domains=[])
    assert "allowed_domains cannot be empty" in str(exc.value)


def test_load_config_with_overrides():
    s = load_config(overrides={"max_item_price": 250.0, "max_total_budget": 800.0})
    assert s.max_item_price == 250.0
    assert s.max_total_budget == 800.0


def test_load_config_from_yaml(tmp_path: Path):
    yaml_file = tmp_path / "procureguard.yaml"
    yaml_file.write_text(
        """
max_item_price: 350.0
max_total_budget: 1200.0
headless: false
allowed_domains:
  - supplier1.local
  - supplier2.local
""",
        encoding="utf-8",
    )
    s = load_config(yaml_path=str(yaml_file))
    assert s.max_item_price == 350.0
    assert s.max_total_budget == 1200.0
    assert s.headless is False
    assert s.allowed_domains == ["supplier1.local", "supplier2.local"]


def test_load_config_from_env_vars(monkeypatch):
    monkeypatch.setenv("PROCUREGUARD_MAX_ITEM_PRICE", "400.0")
    monkeypatch.setenv("PROCUREGUARD_MAX_TOTAL_BUDGET", "1000.0")
    monkeypatch.setenv("PROCUREGUARD_HEADLESS", "false")
    monkeypatch.setenv("PROCUREGUARD_ALLOWED_DOMAINS", "local1.test, local2.test")

    s = load_config()
    assert s.max_item_price == 400.0
    assert s.max_total_budget == 1000.0
    assert s.headless is False
    assert s.allowed_domains == ["local1.test", "local2.test"]
