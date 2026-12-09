"""Core domain entities for the browser procurement workflow."""

from enum import Enum
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, computed_field


class BrowserTaskMode(str, Enum):
    """Supported autonomous browser agent workflow modes."""
    PROCUREMENT = "PROCUREMENT"
    RESEARCH = "RESEARCH"
    FORM_WORKFLOW = "FORM_WORKFLOW"
    SITE_AUDIT = "SITE_AUDIT"
    PAGE_WATCHER = "PAGE_WATCHER"
    TRAVEL_BOOKING = "TRAVEL_BOOKING"
    MEDIA_NEWS = "MEDIA_NEWS"
    DYNAMIC_COMMAND = "DYNAMIC_COMMAND"


class AgentState(str, Enum):
    """Operational states of the ProcureGuard browser automation agent."""
    IDLE = "IDLE"
    NAVIGATING = "NAVIGATING"
    EXTRACTING = "EXTRACTING"
    EVALUATING = "EVALUATING"
    ADDING_TO_CART = "ADDING_TO_CART"
    WAITING_FOR_HUMAN_APPROVAL = "WAITING_FOR_HUMAN_APPROVAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    KILLED = "KILLED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class ProductListing(BaseModel):
    """Normalized product offer extracted from a supplier website."""
    id: str = Field(description="Unique identifier or SKU from the supplier catalog")
    vendor_name: str = Field(description="Display name of the vendor (e.g. Apex Office)")
    vendor_domain: str = Field(description="Hostname or domain of the supplier website")
    title: str = Field(description="Product title/name")
    price: float = Field(ge=0.0, description="Unit price before shipping and taxes")
    currency: str = Field(default="USD", description="Currency code (e.g. USD)")
    shipping_fee: float = Field(default=0.0, ge=0.0, description="Estimated shipping cost")
    in_stock: bool = Field(default=True, description="Whether the item is currently available")
    rating: Optional[float] = Field(default=None, ge=0.0, le=5.0, description="User star rating")
    url: str = Field(default="", description="Direct URL to product details or search hit")
    raw_description: str = Field(default="", description="Unsanitized raw text extracted from page")

    @computed_field
    @property
    def total_landed_cost(self) -> float:
        """Total cost to acquire 1 unit including shipping."""
        return round(self.price + self.shipping_fee, 2)


class ProcurementRequest(BaseModel):
    """Input intent defining what the browser agent must find."""
    query: str = Field(min_length=1, description="Search term for the product, e.g. 'Ergonomic Desk Chair'")
    max_price_per_unit: float = Field(gt=0.0, description="Hard upper bound for single unit cost")
    quantity: int = Field(default=1, gt=0, le=50, description="Quantity to purchase")
    category: Optional[str] = Field(default=None, description="Product category filter")
    required_keywords: List[str] = Field(default_factory=list, description="Keywords that must match")


class CartItem(BaseModel):
    """An item placed into a supplier's cart."""
    listing_id: str
    vendor_name: str
    title: str
    unit_price: float = Field(ge=0.0)
    shipping_fee: float = Field(ge=0.0, default=0.0)
    quantity: int = Field(gt=0, default=1)

    @computed_field
    @property
    def total_cost(self) -> float:
        """Item subtotal + shipping."""
        return round((self.unit_price * self.quantity) + self.shipping_fee, 2)


class CartState(BaseModel):
    """Snapshot of a supplier shopping cart before final checkout."""
    vendor_name: str
    vendor_domain: str
    items: List[CartItem] = Field(default_factory=list)
    is_at_checkout: bool = Field(default=False, description="Whether the browser reached checkout")

    @computed_field
    @property
    def subtotal(self) -> float:
        return round(sum(item.unit_price * item.quantity for item in self.items), 2)

    @computed_field
    @property
    def shipping_total(self) -> float:
        return round(sum(item.shipping_fee for item in self.items), 2)

    @computed_field
    @property
    def grand_total(self) -> float:
        return round(self.subtotal + self.shipping_total, 2)


class BrowserTaskRequest(BaseModel):
    """Request payload for universal multi-purpose browser automation tasks."""
    mode: BrowserTaskMode
    urls: List[str] = Field(min_length=1, description="Target URLs to browse or audit")
    fields: Dict[str, str] = Field(default_factory=dict, description="Form field values for FORM_WORKFLOW")
    submit_selector: Optional[str] = Field(default=None, description="Optional selector of submit button to halt before")
    strict_quarantine: bool = Field(default=True, description="Quarantine hostile prompt injections")


class BrowserTaskResult(BaseModel):
    """Structured output produced by universal browser automation modes."""
    mode: BrowserTaskMode
    target_url: str
    status: str
    title: str = ""
    summary: Dict[str, Any] = Field(default_factory=dict)
    findings: List[Dict[str, Any]] = Field(default_factory=list)
    traps_detected: List[str] = Field(default_factory=list)
    markdown_report: str = ""
    requires_human_approval: bool = False
    observed_elements: Dict[str, Any] = Field(default_factory=dict)


class BrowserAction(BaseModel):
    """A single atomic Playwright browser instruction in a dynamic plan."""
    action: str = Field(description="Action verb: goto, click, fill, select, search, scroll, wait, extract, screenshot")
    target: Optional[str] = Field(default=None, description="URL, visible text, field identifier, or CSS selector")
    value: Optional[str] = Field(default=None, description="Input value, search query, or direction")
    requires_approval: bool = Field(default=False, description="True when action mutates external state/submits")


class DynamicInstructionPlan(BaseModel):
    """Structured plan derived from a natural-language user prompt."""
    instruction: str
    routed_mode: BrowserTaskMode
    planner_source: str = Field(default="deterministic_nlu", description="deterministic_nlu or llm")
    urls: List[str] = Field(default_factory=list)
    procurement_query: Optional[str] = None
    procurement_max_price: float = 300.0
    procurement_quantity: int = 1
    travel_params: Dict[str, Any] = Field(default_factory=dict)
    media_params: Dict[str, Any] = Field(default_factory=dict)
    actions: List[BrowserAction] = Field(default_factory=list)


class DynamicInstructionRequest(BaseModel):
    """Natural-language instruction submitted to the dynamic browser agent."""
    instruction: str = Field(min_length=2)
    base_url: str = Field(default="http://localhost:8000")
    execution_target: str = Field(default="sandbox", description="'sandbox' (local portals) or 'live' (external web)")
    auto_allow_domain: bool = Field(default=False)
    strict_quarantine: bool = Field(default=True)
    headless: bool = Field(default=True)
    max_steps: int = Field(default=15, ge=1, le=50)
    max_retries: int = Field(default=2, ge=0, le=5)
