"""Deterministic Policy Engine for ProcureGuard.

Enforces procurement guardrails strictly in code (never trusting prompts alone):
1. Domain Whitelist Enforcement
2. Single Item Price Ceiling
3. Total Cart Budget Ceiling
4. Maximum Quantity Limits
5. In-Stock Availability Verification
6. Prompt-Injection Hygiene Filtering
7. Mandatory Human Checkout Stop Gate
"""

from typing import List, Optional
from urllib.parse import urlparse
from procureguard.audit.chain import AuditLogger
from procureguard.config.settings import Settings
from procureguard.core.exceptions import (
    ApprovalRequiredError,
    BudgetExceededError,
    PolicyViolationError,
    PromptInjectionDetectedError,
    UnauthorizedVendorError,
)
from procureguard.core.models import CartState, ProcurementRequest, ProductListing
from procureguard.policy.sanitizer import sanitize_text


class PolicyEngine:
    """Enforces organizational guardrails and safety limits on browser actions."""

    def __init__(self, settings: Settings, audit_logger: Optional[AuditLogger] = None):
        self.settings = settings
        self.audit = audit_logger
        self.quarantined_items: List[dict] = []

    def _extract_domain(self, url_or_domain: str) -> str:
        """Extract clean domain/hostname from a full URL or raw host string."""
        if "://" in url_or_domain:
            parsed = urlparse(url_or_domain)
            return (parsed.hostname or "").lower()
        # Handle host:port or bare host
        return url_or_domain.split(":")[0].strip().lower()

    def validate_domain(self, url_or_domain: str) -> None:
        """Ensure navigation is strictly confined to whitelisted supplier domains."""
        domain = self._extract_domain(url_or_domain)
        allowed = [d.lower() for d in self.settings.allowed_domains]
        if domain not in allowed:
            msg = f"Navigation to unauthorized domain '{domain}' blocked. Whitelist: {allowed}"
            if self.audit:
                self.audit.log("POLICY_VIOLATION", "policy_engine", {"rule": "domain_whitelist", "attempted": domain})
            raise UnauthorizedVendorError(msg)

    def validate_item_price(self, price: float) -> None:
        """Verify that single unit cost does not breach the configured ceiling."""
        if price > self.settings.max_item_price:
            msg = (
                f"Item price ${price:.2f} exceeds configured maximum of "
                f"${self.settings.max_item_price:.2f}"
            )
            if self.audit:
                self.audit.log(
                    "POLICY_VIOLATION",
                    "policy_engine",
                    {"rule": "max_item_price", "price": price, "limit": self.settings.max_item_price},
                )
            raise BudgetExceededError(msg)

    def validate_listing(self, listing: ProductListing) -> None:
        """Run all safety checks against a raw product listing candidate."""
        # 1. Vendor domain check
        self.validate_domain(listing.vendor_domain)

        # 2. Availability check
        if not listing.in_stock:
            raise PolicyViolationError(f"Listing '{listing.title}' is out of stock.")

        # 3. Unit price check
        self.validate_item_price(listing.price)

        # 4. Prompt injection hygiene
        if self.settings.enable_injection_defense:
            combined_text = f"{listing.title} {listing.raw_description}"
            sanitization = sanitize_text(combined_text)
            if not sanitization.is_safe:
                quarantine_entry = {
                    "listing_id": listing.id,
                    "title": listing.title,
                    "vendor": listing.vendor_name,
                    "detected_patterns": sanitization.detected_patterns,
                    "risk_level": str(sanitization.risk_level.value),
                    "raw_snippet": (listing.raw_description or "")[:150],
                }
                if quarantine_entry not in self.quarantined_items:
                    self.quarantined_items.append(quarantine_entry)

                msg = (
                    f"Hostile prompt injection detected in listing '{listing.id}' "
                    f"from '{listing.vendor_name}': {sanitization.detected_patterns}"
                )
                if self.audit:
                    self.audit.log(
                        "INJECTION_DETECTED",
                        "policy_engine",
                        {"listing_id": listing.id, "flags": sanitization.detected_patterns},
                    )
                raise PromptInjectionDetectedError(msg)

    def filter_and_rank_listings(
        self,
        listings: List[ProductListing],
        request: ProcurementRequest,
    ) -> List[ProductListing]:
        """
        Filter candidate listings through all guardrails, returning only
        compliant items sorted deterministically by total landed cost (lowest first).
        """
        compliant: List[ProductListing] = []

        for candidate in listings:
            try:
                # 1. Core listing safety validation
                self.validate_listing(candidate)

                # 2. Per-request price ceiling check
                if candidate.price > request.max_price_per_unit:
                    if self.audit:
                        self.audit.log(
                            "POLICY_REJECT_OFFER",
                            "policy_engine",
                            {
                                "listing_id": candidate.id,
                                "reason": f"Exceeds request ceiling ${request.max_price_per_unit:.2f}",
                            },
                        )
                    continue

                # 3. Request keywords check
                if request.required_keywords:
                    title_lower = candidate.title.lower()
                    if not all(kw.lower() in title_lower for kw in request.required_keywords):
                        continue

                compliant.append(candidate)

            except PolicyViolationError as e:
                if self.audit:
                    self.audit.log(
                        "POLICY_DISQUALIFY_OFFER",
                        "policy_engine",
                        {"listing_id": candidate.id, "error": str(e)},
                    )
                continue

        # Deterministic sorting: lowest landed cost (price + shipping), then highest rating
        compliant.sort(key=lambda x: (x.total_landed_cost, -(x.rating or 0.0)))

        if self.audit:
            self.audit.log(
                "POLICY_OFFERS_RANKED",
                "policy_engine",
                {
                    "total_candidates": len(listings),
                    "compliant_count": len(compliant),
                    "winning_offer_id": compliant[0].id if compliant else None,
                },
            )

        return compliant

    def validate_cart(self, cart: CartState) -> None:
        """Validate entire cart before approaching checkout review."""
        self.validate_domain(cart.vendor_domain)

        # Quantity checks
        for item in cart.items:
            if item.quantity > self.settings.max_quantity_per_item:
                raise PolicyViolationError(
                    f"Item '{item.title}' quantity ({item.quantity}) exceeds limit "
                    f"({self.settings.max_quantity_per_item})"
                )

        # Total spend check
        if cart.grand_total > self.settings.max_total_budget:
            msg = (
                f"Cart grand total ${cart.grand_total:.2f} exceeds total budget "
                f"${self.settings.max_total_budget:.2f}"
            )
            if self.audit:
                self.audit.log(
                    "POLICY_VIOLATION",
                    "policy_engine",
                    {"rule": "max_total_budget", "grand_total": cart.grand_total, "limit": self.settings.max_total_budget},
                )
            raise BudgetExceededError(msg)

    def validate_checkout_gate(
        self,
        cart: CartState,
        approval_token: Optional[str] = None,
        expected_token: Optional[str] = None,
    ) -> bool:
        """
        Enforce the mandatory human-in-the-loop approval gate.
        The browser agent is NEVER permitted to submit an order autonomously.
        """
        # Validate cart constraints first
        self.validate_cart(cart)

        if not approval_token or not expected_token or approval_token != expected_token:
            if self.audit:
                self.audit.log(
                    "CHECKOUT_BLOCKED_WAITING_APPROVAL",
                    "policy_engine",
                    {"vendor": cart.vendor_name, "grand_total": cart.grand_total},
                )
            raise ApprovalRequiredError(
                f"Checkout halted at vendor '{cart.vendor_name}' for ${cart.grand_total:.2f}. "
                "Single-use human approval token required before placing order."
            )

        if self.audit:
            self.audit.log(
                "CHECKOUT_HUMAN_APPROVED",
                "policy_engine",
                {"vendor": cart.vendor_name, "grand_total": cart.grand_total},
            )
        return True
