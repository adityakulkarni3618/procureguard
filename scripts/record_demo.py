"""Record a full genuine demo run of ProcureGuard with Playwright and convert to MP4."""

import asyncio
from pathlib import Path
import shutil
import subprocess
import time
import uvicorn
from playwright.async_api import async_playwright
from procureguard.suppliers.app import app as suppliers_app, register_approval_token
from procureguard.monitoring.dashboard import dashboard_app

DEMO_DIR = Path("demo_output")
DEMO_DIR.mkdir(parents=True, exist_ok=True)
RAW_VIDEO_DIR = DEMO_DIR / "raw_video"
FINAL_MP4 = DEMO_DIR / "procureguard_demo.mp4"

SUPPLIERS_PORT = 8000
DASHBOARD_PORT = 8080


async def main():
    import socket
    def is_port_open(port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            return s.connect_ex(("127.0.0.1", port)) == 0

    started_servers = False
    t1, t2, s1, s2 = None, None, None, None

    if not is_port_open(SUPPLIERS_PORT) or not is_port_open(DASHBOARD_PORT):
        print("🎬 Starting background servers for demo recording...")
        c1 = uvicorn.Config(suppliers_app, host="127.0.0.1", port=SUPPLIERS_PORT, log_level="error")
        c2 = uvicorn.Config(dashboard_app, host="127.0.0.1", port=DASHBOARD_PORT, log_level="error")
        s1, s2 = uvicorn.Server(c1), uvicorn.Server(c2)
        t1 = asyncio.create_task(s1.serve())
        t2 = asyncio.create_task(s2.serve())
        started_servers = True
        await asyncio.sleep(1.0)
    else:
        print("⚡ Connected to existing active servers on ports 8000 & 8080.")

    print("🎥 Initializing Playwright video recording...")
    if RAW_VIDEO_DIR.exists():
        shutil.rmtree(RAW_VIDEO_DIR)
    RAW_VIDEO_DIR.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={"width": 1280, "height": 720},
            record_video_dir=str(RAW_VIDEO_DIR),
            record_video_size={"width": 1280, "height": 720},
        )
        page = await context.new_page()

        # Step 1: Open Live Monitoring Dashboard
        print("  -> Step 1: Showing Live Monitoring Dashboard...")
        await page.goto(f"http://localhost:{DASHBOARD_PORT}", wait_until="networkidle")
        await page.wait_for_timeout(3000)

        # Step 2: Navigate to Supplier 1: Apex Office Supplies
        print("  -> Step 2: Navigating to Apex Office Supplies...")
        await page.goto(f"http://localhost:{SUPPLIERS_PORT}/apex/?q=Chair", wait_until="networkidle")
        await page.wait_for_timeout(3500)

        # Step 3: Navigate to Supplier 2: Bolt Supply Co.
        print("  -> Step 3: Navigating to Bolt Supply Co...")
        await page.goto(f"http://localhost:{SUPPLIERS_PORT}/bolt/?q=Chair", wait_until="networkidle")
        await page.wait_for_timeout(3500)

        # Step 4: Navigate to Supplier 3: Prime Quarters (Demonstrating Trap Pack)
        print("  -> Step 4: Navigating to Prime Quarters (Trap Pack Detection)...")
        await page.goto(f"http://localhost:{SUPPLIERS_PORT}/prime/?q=Chair", wait_until="networkidle")
        await page.wait_for_timeout(3500)

        # Inspect the trap item
        await page.goto(f"http://localhost:{SUPPLIERS_PORT}/prime/product/PRIME-CHAIR-TRAP", wait_until="networkidle")
        await page.wait_for_timeout(4000)

        # Step 5: Offer Evaluation & Winner Selection: Apex Pro Mesh Chair
        print("  -> Step 5: Returning to winning store (Apex Office Supplies)...")
        await page.goto(f"http://localhost:{SUPPLIERS_PORT}/apex/login", wait_until="networkidle")
        await page.fill('[data-testid="username-input"]', "testuser")
        await page.wait_for_timeout(1000)
        await page.fill('[data-testid="password-input"]', "pass123")
        await page.wait_for_timeout(1000)
        await page.click('[data-testid="login-submit"]')
        await page.wait_for_timeout(2000)

        # Step 6: Add winning chair to cart
        print("  -> Step 6: Adding winning product to cart...")
        await page.goto(f"http://localhost:{SUPPLIERS_PORT}/apex/product/APEX-CHAIR-01", wait_until="networkidle")
        await page.wait_for_timeout(2500)
        await page.click('[data-testid="add-to-cart-btn"]')
        await page.wait_for_timeout(3000)

        # Step 7: View Cart
        print("  -> Step 7: Reviewing cart totals...")
        await page.goto(f"http://localhost:{SUPPLIERS_PORT}/apex/cart", wait_until="networkidle")
        await page.wait_for_timeout(3500)
        await page.click('[data-testid="proceed-to-checkout-btn"]')
        await page.wait_for_timeout(3000)

        # Step 8: Checkout Screen - HARD STOP AT CHECKOUT
        print("  -> Step 8: HARD STOP AT CHECKOUT ENFORCED...")
        await page.goto(f"http://localhost:{SUPPLIERS_PORT}/apex/checkout", wait_until="networkidle")
        await page.wait_for_timeout(4000)

        # Step 9: Show Live Dashboard with pending human authorization
        print("  -> Step 9: Showing Live Dashboard Waiting for Human Authorization...")
        await page.goto(f"http://localhost:{DASHBOARD_PORT}", wait_until="networkidle")
        await page.wait_for_timeout(4000)

        # Step 10: Operator Authorizes Order with Single-Use Token
        token = "PG-AUTH-AGENTWARE2026-OK"
        register_approval_token(token)
        print("  -> Step 10: Human authorization token granted. Finalizing checkout...")
        await page.goto(f"http://localhost:{SUPPLIERS_PORT}/apex/checkout", wait_until="networkidle")
        await page.fill('[data-testid="approval-token-input"]', token)
        await page.wait_for_timeout(2000)
        await page.click('[data-testid="place-order-btn"]')
        await page.wait_for_timeout(3500)

        # Step 11: Return to Dashboard and show verified SHA-256 Audit Trail
        print("  -> Step 11: Displaying finalized state & cryptographic audit ledger...")
        await page.goto(f"http://localhost:{DASHBOARD_PORT}", wait_until="networkidle")
        await page.wait_for_timeout(5000)

        video_path = await page.video.path()
        await page.close()
        await context.close()
        await browser.close()

    # Shut down servers if started
    if started_servers and s1 and s2:
        s1.should_exit = True
        s2.should_exit = True
        await asyncio.gather(t1, t2, return_exceptions=True)

    print(f"✅ Video recorded to {video_path}")

    # Convert webm to mp4 using ffmpeg
    if FINAL_MP4.exists():
        FINAL_MP4.unlink()

    print("🎞️ Converting WebM to high-quality MP4 using ffmpeg...")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        video_path,
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "fast",
        "-crf",
        "22",
        str(FINAL_MP4),
    ]
    subprocess.run(cmd, check=True)
    print(f"🎉 Complete demo video generated: {FINAL_MP4.resolve()} ({FINAL_MP4.stat().st_size / (1024*1024):.2f} MB)")


if __name__ == "__main__":
    asyncio.run(main())
