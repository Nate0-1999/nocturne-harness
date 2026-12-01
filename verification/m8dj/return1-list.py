"""A-121 rendered check of the installed Stage list in the two-conversation walk."""

import argparse
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.async_api import async_playwright


async def check(port: int, output: Path, phase: str) -> None:
    reason = "Damaged conversation. Restore its journal from a verified backup"
    reason += " and restart." if phase == "before" else "."
    with TemporaryDirectory(prefix="m8dj-list-", dir=output) as profile:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch_persistent_context(profile, headless=True)
            try:
                page = browser.pages[0]
                for width, height, label in ((1450, 960, "desktop"), (390, 844, "phone")):
                    await page.set_viewport_size({"width": width, "height": height})
                    await page.goto(f"http://127.0.0.1:{port}", wait_until="domcontentloaded")
                    frame = page.frame_locator('[data-testid="rack-plugin-frame-threads"]').first
                    nav = frame.get_by_test_id("thread-list")
                    damaged = nav.locator("[data-thread-id]").filter(has_text="Orchard notebook")
                    await damaged.get_by_text(reason, exact=True).wait_for()
                    assert await damaged.locator('[aria-disabled="true"]').count() == 1
                    assert await damaged.get_by_role("button").count() == 0
                    healthy = nav.locator("[data-thread-id]").filter(has_text="Garden notebook")
                    assert await healthy.get_by_role("button").first.is_enabled()
                    await nav.screenshot(path=output / f"{phase}-{label}.png")
                    print(f"{width}px: Orchard shows recovery and is disabled; Garden selectable.")
            finally:
                await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("output", type=Path)
    parser.add_argument("phase", choices=("before", "after"))
    args = parser.parse_args()
    asyncio.run(check(args.port, args.output, args.phase))
