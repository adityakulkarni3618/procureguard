"""Single-Use Cryptographic Human Approval Token Manager."""

from datetime import datetime, timezone, timedelta
import secrets
from typing import Dict, Optional
from pydantic import BaseModel, Field
from procureguard.suppliers.app import register_approval_token


class ApprovalToken(BaseModel):
    token: str
    vendor_name: str
    grand_total: float
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    expires_at: datetime
    is_used: bool = False


class TokenManager:
    """Issues and validates single-use human authorization tokens for checkout."""

    def __init__(self, token_ttl_minutes: int = 15):
        self.ttl = timedelta(minutes=token_ttl_minutes)
        self.tokens: Dict[str, ApprovalToken] = {}

    def issue_token(self, vendor_name: str, grand_total: float) -> ApprovalToken:
        """Generate a cryptographically secure, time-limited single-use token."""
        raw_token = f"PG-AUTH-{secrets.token_urlsafe(16)}"
        now = datetime.now(timezone.utc)
        record = ApprovalToken(
            token=raw_token,
            vendor_name=vendor_name,
            grand_total=grand_total,
            created_at=now,
            expires_at=now + self.ttl,
        )
        self.tokens[raw_token] = record
        # Register with mock supplier web backend so supplier accepts it
        register_approval_token(raw_token)
        return record

    def validate_and_consume(self, token_str: str) -> Optional[ApprovalToken]:
        """Validate token exists, is unspent, and not expired; then mark consumed."""
        if not token_str or token_str not in self.tokens:
            return None

        record = self.tokens[token_str]
        now = datetime.now(timezone.utc)

        if record.is_used or now > record.expires_at:
            return None

        record.is_used = True
        return record
