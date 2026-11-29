"""DOM Extraction utilities for supplier catalogs and cart pages."""

import re
from typing import List, Optional
from urllib.parse import urlparse
from playwright.async_api import Page
from procureguard.core.models import CartItem, CartState, ProductListing


def _clean_price(text: Optional[str]) -> float:
    """Extract numeric float from price strings like '$199.99' or '+$15.00 shipping'."""
    if not text:
        return 0.0
    match = re.search(r"(\d+(?:\.\d{1,2})?)", text)
    if match:
        return float(match.group(1))
    return 0.0


class SupplierExtractor:
    """Extracts strongly typed listings and cart states from supplier HTML."""

    @staticmethod
    async def extract_catalog_listings(page: Page, vendor_name: str) -> List[ProductListing]:
        """Scrape all visible product cards on the current catalog search page."""
        parsed = urlparse(page.url)
        vendor_domain = parsed.hostname or "localhost"

        cards = await page.locator('[data-testid="product-card"]').all()
        listings: List[ProductListing] = []

        for card in cards:
            product_id = await card.get_attribute("data-product-id") or ""
            
            title_el = card.locator('[data-testid="product-title"]')
            title = (await title_el.inner_text()).strip() if await title_el.count() > 0 else "Unknown Product"

            price_el = card.locator('[data-testid="product-price"]')
            price_raw = await price_el.inner_text() if await price_el.count() > 0 else "0"
            price = _clean_price(price_raw)

            shipping_el = card.locator('[data-testid="product-shipping"]')
            shipping_raw = await shipping_el.inner_text() if await shipping_el.count() > 0 else "0"
            shipping_fee = _clean_price(shipping_raw)

            stock_el = card.locator('[data-testid="stock-badge"]')
            stock_text = await stock_el.inner_text() if await stock_el.count() > 0 else ""
            in_stock = "in stock" in stock_text.lower()

            desc_el = card.locator('[data-testid="product-description"]')
            raw_desc = (await desc_el.inner_text()).strip() if await desc_el.count() > 0 else ""

            link_el = card.locator('a[data-testid="product-title"]')
            href = await link_el.get_attribute("href") if await link_el.count() > 0 else ""
            url = f"{parsed.scheme}://{parsed.netloc}{href}" if href.startswith("/") else href

            listings.append(
                ProductListing(
                    id=product_id,
                    vendor_name=vendor_name,
                    vendor_domain=vendor_domain,
                    title=title,
                    price=price,
                    shipping_fee=shipping_fee,
                    in_stock=in_stock,
                    url=url,
                    raw_description=raw_desc,
                )
            )

        return listings

    @staticmethod
    async def extract_cart_state(page: Page, vendor_name: str) -> CartState:
        """Parse cart items, subtotal, and grand total from the cart or checkout page."""
        parsed = urlparse(page.url)
        vendor_domain = parsed.hostname or "localhost"
        is_checkout = "/checkout" in page.url

        items: List[CartItem] = []
        rows = await page.locator('[data-testid="cart-row"]').all()

        for row in rows:
            item_id = await row.get_attribute("data-item-id") or ""
            title = (await row.locator("strong").inner_text()).strip()
            
            unit_price_raw = await row.locator('[data-testid="item-unit-price"]').inner_text()
            unit_price = _clean_price(unit_price_raw)

            qty_raw = await row.locator('[data-testid="item-quantity"]').inner_text()
            quantity = int(_clean_price(qty_raw) or 1)

            shipping_raw = await row.locator('[data-testid="item-shipping"]').inner_text()
            shipping_fee = _clean_price(shipping_raw)

            items.append(
                CartItem(
                    listing_id=item_id,
                    vendor_name=vendor_name,
                    title=title,
                    unit_price=unit_price,
                    shipping_fee=shipping_fee,
                    quantity=quantity,
                )
            )

        return CartState(
            vendor_name=vendor_name,
            vendor_domain=vendor_domain,
            items=items,
            is_at_checkout=is_checkout,
        )
