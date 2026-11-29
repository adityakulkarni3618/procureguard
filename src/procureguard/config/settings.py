"""Configuration loader and environment schema for ProcureGuard."""

import os
from pathlib import Path
from typing import List, Optional
import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, Field, field_validator


class Settings(BaseModel):
    """Immutable, strongly typed runtime settings for ProcureGuard."""
    env: str = Field(default="development", description="Environment: development, staging, production")
    log_level: str = Field(default="INFO", description="Log verbosity")
    headless: bool = Field(default=True, description="Run Playwright in headless mode")
    browser_timeout_ms: int = Field(default=15000, gt=0, description="Browser action timeout in ms")

    # Policy & Safety Guardrails (in code)
    max_item_price: float = Field(default=500.0, gt=0.0, description="Hard cap on single item price (USD)")
    max_total_budget: float = Field(default=1500.0, gt=0.0, description="Hard cap on total cart spend (USD)")
    max_quantity_per_item: int = Field(default=10, gt=0, description="Max units allowed per order")
    allowed_domains: List[str] = Field(
        default_factory=lambda: ["localhost", "127.0.0.1", "mock-apex.local", "mock-bolt.local", "mock-prime.local"],
        description="Strict domain whitelist for browser navigation",
    )
    enable_injection_defense: bool = Field(
        default=True, description="Sanitize raw page texts against prompt-injection traps"
    )

    # Audit Trail
    audit_log_path: str = Field(default="logs/audit_trail.jsonl", description="Path to hash-chained audit ledger")

    # Service Ports
    mock_suppliers_port: int = Field(default=8000, gt=1024, lt=65535, description="Port for mock stores")
    dashboard_port: int = Field(default=8080, gt=1024, lt=65535, description="Port for monitoring dashboard")

    @field_validator("allowed_domains")
    @classmethod
    def validate_allowed_domains(cls, v: List[str]) -> List[str]:
        if not v:
            raise ValueError("allowed_domains cannot be empty; at least one domain must be whitelisted.")
        # Normalize to lowercase and strip whitespace
        return [d.strip().lower() for d in v if d.strip()]

    @field_validator("max_total_budget")
    @classmethod
    def validate_budget_relation(cls, v: float, info) -> float:
        max_item = info.data.get("max_item_price")
        if max_item is not None and v < max_item:
            raise ValueError(f"max_total_budget ({v}) cannot be less than max_item_price ({max_item})")
        return v


def _parse_list(val: Optional[str]) -> Optional[List[str]]:
    """Parse comma-separated string into a list of strings."""
    if val is None:
        return None
    return [item.strip() for item in val.split(",") if item.strip()]


def load_config(
    env_file: Optional[str] = None,
    yaml_path: Optional[str] = None,
    overrides: Optional[dict] = None,
) -> Settings:
    """
    Load settings with precedence:
    1. overrides (dict passed directly)
    2. OS environment variables (prefixed with PROCUREGUARD_)
    3. .env file
    4. YAML configuration file (if specified)
    5. Default Settings
    """
    config_dict = {}

    # 1. Load from YAML if provided and exists
    if yaml_path and os.path.exists(yaml_path):
        with open(yaml_path, "r", encoding="utf-8") as f:
            yaml_data = yaml.safe_load(f)
            if isinstance(yaml_data, dict):
                config_dict.update(yaml_data)

    # 2. Load from .env file
    dot_env_path = env_file or ".env"
    if os.path.exists(dot_env_path):
        env_vars = dotenv_values(dot_env_path)
        for k, v in env_vars.items():
            if v is None:
                continue
            clean_key = k.removeprefix("PROCUREGUARD_").lower()
            if clean_key == "allowed_domains":
                config_dict[clean_key] = _parse_list(v)
            else:
                config_dict[clean_key] = v

    # 3. Load from OS environment variables
    for k, v in os.environ.items():
        if k.startswith("PROCUREGUARD_"):
            clean_key = k[len("PROCUREGUARD_") :].lower()
            if clean_key == "allowed_domains":
                config_dict[clean_key] = _parse_list(v)
            else:
                config_dict[clean_key] = v

    # 4. Apply explicit dictionary overrides
    if overrides:
        config_dict.update(overrides)

    # Convert string types for known numerical/boolean fields if loaded from env
    if "headless" in config_dict and isinstance(config_dict["headless"], str):
        config_dict["headless"] = config_dict["headless"].lower() in ("true", "1", "yes")
    if "enable_injection_defense" in config_dict and isinstance(config_dict["enable_injection_defense"], str):
        config_dict["enable_injection_defense"] = config_dict["enable_injection_defense"].lower() in ("true", "1", "yes")
    if "browser_timeout_ms" in config_dict and isinstance(config_dict["browser_timeout_ms"], str):
        config_dict["browser_timeout_ms"] = int(config_dict["browser_timeout_ms"])
    if "max_item_price" in config_dict and isinstance(config_dict["max_item_price"], str):
        config_dict["max_item_price"] = float(config_dict["max_item_price"])
    if "max_total_budget" in config_dict and isinstance(config_dict["max_total_budget"], str):
        config_dict["max_total_budget"] = float(config_dict["max_total_budget"])
    if "max_quantity_per_item" in config_dict and isinstance(config_dict["max_quantity_per_item"], str):
        config_dict["max_quantity_per_item"] = int(config_dict["max_quantity_per_item"])
    if "mock_suppliers_port" in config_dict and isinstance(config_dict["mock_suppliers_port"], str):
        config_dict["mock_suppliers_port"] = int(config_dict["mock_suppliers_port"])
    if "dashboard_port" in config_dict and isinstance(config_dict["dashboard_port"], str):
        config_dict["dashboard_port"] = int(config_dict["dashboard_port"])

    return Settings(**config_dict)
