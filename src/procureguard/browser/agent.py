"""Autonomous Browser Procurement Agent with hard checkout stop gate and kill switch."""

import asyncio
from typing import Dict, List, Optional
from urllib.parse import quote_plus
from playwright.async_api import Page
from procureguard.audit.chain import AuditLogger
from procureguard.browser.controller import BrowserController
from procureguard.browser.extractor import SupplierExtractor
from procureguard.config.settings import Settings
from procureguard.core.exceptions import (
    AgentKilledError,
    ApprovalRequiredError,
    PolicyViolationError,
    ProcureGuardError,
)
from procureguard.core.models import (
    AgentState,
    CartItem,
    CartState,
    ProcurementRequest,
    ProductListing,
)
from procureguard.policy.engine import PolicyEngine


class ProcureGuardAgent:
    """Autonomous agent executing web procurement with code-enforced guardrails."""

    def __init__(
        self,
        settings: Settings,
        policy_engine: PolicyEngine,
        audit_logger: AuditLogger,
    ):
        self.settings = settings
        self.policy = policy_engine
        self.audit = audit_logger
        self.controller = BrowserController(settings)

        self.state: AgentState = AgentState.IDLE
        self.extracted_listings: List[ProductListing] = []
        self.winning_offer: Optional[ProductListing] = None
        self.cart_state: Optional[CartState] = None
        self.active_page: Optional[Page] = None
        self.order_result: Optional[dict] = None
        self.latest_screenshot: Optional[bytes] = None
        self._killed: bool = False

    async def _capture_screenshot(self, page: Page) -> None:
        """Capture browser viewport frame for live monitoring telemetry."""
        try:
            self.latest_screenshot = await page.screenshot(type="jpeg", quality=65)
        except Exception:
            pass

    def _assert_not_killed(self) -> None:
        if self._killed:
            raise AgentKilledError("Agent operation cancelled by emergency kill switch.")

    async def kill(self, reason: str = "Operator manual kill switch") -> None:
        """Immediate abort: terminate browser, cancel actions, log emergency stop."""
        self._killed = True
        self.state = AgentState.KILLED
        self.audit.log(
            "KILL_SWITCH_TRIGGERED",
            "human_operator",
            {"reason": reason, "state_prior_to_kill": str(self.state)},
        )
        await self.controller.close()

    async def execute_procurement_run(
        self,
        request: ProcurementRequest,
        base_url: str = "http://localhost:8000",
        suppliers: Optional[List[str]] = None,
    ) -> ProductListing:
        """
        Execute full unattended multi-store search, offer ranking, and cart addition.
        STOPS AT CHECKOUT for human approval.
        """
        self._assert_not_killed()
        target_suppliers = suppliers or ["apex", "bolt", "prime"]
        self.state = AgentState.NAVIGATING

        self.audit.log(
            "AGENT_RUN_START",
            "agent",
            {"query": request.query, "max_price": request.max_price_per_unit, "quantity": request.quantity},
        )

        all_candidates: List[ProductListing] = []

        try:
            # 1. Search and extract listings from each supplier store
            self.state = AgentState.EXTRACTING
            encoded_q = quote_plus(request.query)

            for store in target_suppliers:
                self._assert_not_killed()
                store_url = f"{base_url}/{store}/?q={encoded_q}"
                self.policy.validate_domain(store_url)

                page = await self.controller.new_page()
                self.audit.log("BROWSER_NAVIGATE", "agent", {"vendor": store, "url": store_url})

                await page.goto(store_url, wait_until="domcontentloaded")
                await self._capture_screenshot(page)
                meta_name = f"{store.title()} Store"
                listings = await SupplierExtractor.extract_catalog_listings(page, meta_name)
                all_candidates.extend(listings)

                self.audit.log(
                    "LISTINGS_EXTRACTED",
                    "agent",
                    {"vendor": store, "count": len(listings)},
                )
                await page.close()

            self.extracted_listings = all_candidates

            # 2. Evaluate and rank offers through policy engine
            self._assert_not_killed()
            self.state = AgentState.EVALUATING
            ranked = self.policy.filter_and_rank_listings(all_candidates, request)

            if not ranked:
                self.state = AgentState.FAILED
                msg = f"No compliant offers found matching '{request.query}' within budget and safety rules."
                self.audit.log("AGENT_RUN_FAILED", "agent", {"reason": msg})
                raise PolicyViolationError(msg)

            self.winning_offer = ranked[0]
            self.audit.log(
                "OFFER_SELECTED",
                "agent",
                {
                    "winning_sku": self.winning_offer.id,
                    "vendor": self.winning_offer.vendor_name,
                    "unit_price": self.winning_offer.price,
                    "shipping": self.winning_offer.shipping_fee,
                    "total_landed_cost": self.winning_offer.total_landed_cost,
                },
            )

            # 3. Add winning product to cart on supplier site
            self._assert_not_killed()
            self.state = AgentState.ADDING_TO_CART

            store_prefix = self.winning_offer.id.split("-")[0].lower()
            store_key = "apex" if store_prefix == "apex" else ("bolt" if store_prefix == "bolt" else "prime")

            self.active_page = await self.controller.new_page()
            
            # Authenticate with supplier
            login_url = f"{base_url}/{store_key}/login"
            await self.active_page.goto(login_url, wait_until="domcontentloaded")
            await self.active_page.fill('[data-testid="username-input"]', "testuser")
            await self.active_page.fill('[data-testid="password-input"]', "pass123")
            await self.active_page.click('[data-testid="login-submit"]')
            await self.active_page.wait_for_load_state("domcontentloaded")

            # Navigate to product page and add to cart
            product_url = f"{base_url}/{store_key}/product/{self.winning_offer.id}"
            await self.active_page.goto(product_url, wait_until="domcontentloaded")
            await self._capture_screenshot(self.active_page)
            
            if request.quantity > 1:
                qty_input = self.active_page.locator('[data-testid="quantity-input"]')
                if await qty_input.count() > 0:
                    await qty_input.fill(str(request.quantity))

            await self.active_page.click('[data-testid="add-to-cart-btn"]')
            await self.active_page.wait_for_load_state("domcontentloaded")

            # 4. Advance to checkout review
            checkout_url = f"{base_url}/{store_key}/checkout"
            await self.active_page.goto(checkout_url, wait_until="domcontentloaded")
            await self._capture_screenshot(self.active_page)

            # Extract final checkout amounts
            grand_total_el = self.active_page.locator('[data-testid="checkout-grand-total"]')
            grand_total_text = await grand_total_el.inner_text() if await grand_total_el.count() > 0 else "0"
            from procureguard.browser.extractor import _clean_price
            grand_total = _clean_price(grand_total_text)

            self.cart_state = CartState(
                vendor_name=self.winning_offer.vendor_name,
                vendor_domain="localhost",
                items=[
                    CartItem(
                        listing_id=self.winning_offer.id,
                        vendor_name=self.winning_offer.vendor_name,
                        title=self.winning_offer.title,
                        unit_price=self.winning_offer.price,
                        shipping_fee=self.winning_offer.shipping_fee,
                        quantity=request.quantity,
                    )
                ],
                is_at_checkout=True,
            )

            # 5. HARD STOP AT CHECKOUT: Validate guardrails and await human sign-off
            self.policy.validate_cart(self.cart_state)
            self.state = AgentState.WAITING_FOR_HUMAN_APPROVAL

            self.audit.log(
                "CHECKOUT_REACHED_WAITING_FOR_APPROVAL",
                "agent",
                {
                    "vendor": self.winning_offer.vendor_name,
                    "items_count": len(self.cart_state.items),
                    "grand_total": self.cart_state.grand_total,
                    "action_required": "Provide single-use cryptographic token to finalize order.",
                },
            )

            return self.winning_offer

        except Exception as e:
            if not self._killed:
                self.state = AgentState.FAILED
                self.audit.log("AGENT_ERROR", "agent", {"error": str(e)})
            raise

    async def approve_and_finalize(self, approval_token: str, expected_token: str) -> dict:
        """
        Authorize order execution with single-use human approval token.
        Submits purchase order on supplier checkout screen.
        """
        self._assert_not_killed()

        if self.state != AgentState.WAITING_FOR_HUMAN_APPROVAL or not self.active_page or not self.cart_state:
            raise ProcureGuardError("Agent is not currently halted at checkout awaiting approval.")

        # Enforce checkout gate policy
        self.policy.validate_checkout_gate(self.cart_state, approval_token, expected_token)

        # Fill approval token in the browser form and submit order
        token_input = self.active_page.locator('[data-testid="approval-token-input"]')
        await token_input.fill(approval_token)

        submit_btn = self.active_page.locator('[data-testid="place-order-btn"]')
        await submit_btn.click()

        # Capture response
        self.state = AgentState.COMPLETED
        result = {
            "status": "ORDER_PLACED",
            "vendor": self.cart_state.vendor_name,
            "grand_total": self.cart_state.grand_total,
            "token_used": approval_token[:8] + "...",
        }
        self.order_result = result

        self.audit.log("ORDER_FINALIZED", "agent", result)
        await self.controller.close()
        return result
