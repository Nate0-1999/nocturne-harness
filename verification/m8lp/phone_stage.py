"""Check the rendered M8LP phone Stage against a running, populated verification home."""

import argparse
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def check(url: str, chromium: str, profile: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch_persistent_context(
            profile, executable_path=chromium, headless=True,
            viewport={"width": 390, "height": 844}, has_touch=True,
        )
        try:
            page = browser.pages[0]
            page.goto(url)
            viewport = page.get_by_test_id("stage-viewport")
            expect(viewport).to_be_visible()
            failures = []
            for name in ("Recipe", "Farm", "Conversation"):
                recall = page.get_by_role("navigation", name="Off-screen modules")
                button = recall.get_by_role("button", name=name, exact=True)
                if not button.count():
                    page.get_by_test_id("stage-library-toggle").tap()
                    page.get_by_role("button", name=f"Add {name}", exact=True).tap()
                    page.keyboard.press("Escape")
                if button.count():
                    button.tap()
                frame = viewport.locator(f'[data-rack-module="{name.lower()}"]').last
                box = frame.bounding_box()
                if box is None or box["width"] > 390:
                    failures.append(f"{name} exceeds the viewport: {box}")
            for mode in ("Focused", "Deck"):
                frame.get_by_role("button", name=mode, exact=True).tap()
                choice = "stack" if mode == "Deck" else "focused"
                inner = frame.frame_locator(f'iframe[src*="conversation_mode={choice}"]')
                ready = ".symphony-deck" if mode == "Deck" else ".chat-header"
                expect(inner.locator(ready)).to_be_attached()
                if mode == "Deck":
                    expect(inner.locator(".symphony-deck")).to_be_visible()
                transcript = inner.get_by_test_id("transcript")
                height = transcript.bounding_box()["height"] if transcript.count() else 0
                frame_height = frame.bounding_box()["height"]
                print(f"{mode}: {height:.1f} of {frame_height:.1f} CSS pixels")
                if height < frame_height / 2:
                    failures.append(f"{mode} messages use less than half the frame")
            assert not failures, "\n".join(failures)
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("chromium")
    parser.add_argument("profile", type=Path)
    args = parser.parse_args()
    check(args.url, args.chromium, args.profile)
