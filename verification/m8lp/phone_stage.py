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
            tabs = page.get_by_role("tablist", name="Stage layers")
            assert tabs.get_by_role("tab").count() >= 3
            library = page.get_by_test_id("stage-library-toggle").bounding_box()
            if library["x"] < 0 or library["x"] + library["width"] > 390:
                failures.append(f"Library extends outside the phone: {library}")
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
                bar = recall.bounding_box()
                stage = viewport.bounding_box()
                if bar and bar["y"] < stage["y"] + stage["height"] - 0.5:
                    failures.append(f"Off-screen bar overlaps the Stage while viewing {name}")
            for mode in ("Focused", "Deck"):
                frame.get_by_role("button", name=mode, exact=True).tap()
                choice = "stack" if mode == "Deck" else "focused"
                inner = frame.frame_locator(f'iframe[src*="conversation_mode={choice}"]')
                ready = ".symphony-deck" if mode == "Deck" else ".chat-header"
                expect(inner.locator(ready)).to_be_attached()
                if mode == "Deck":
                    card = inner.locator(".deck-proposal").first
                    expect(card).to_be_visible()
                    box = frame.bounding_box()
                    top, bottom = box["y"], box["y"] + box["height"]
                    left, right = box["x"], box["x"] + box["width"]
                    for control in [card, *card.get_by_role("button").all()]:
                        bounds = control.bounding_box()
                        if not bounds or not (
                            top <= bounds["y"] and bounds["y"] + bounds["height"] <= bottom
                            and left <= bounds["x"] and bounds["x"] + bounds["width"] <= right
                        ):
                            failures.append(f"Waiting card or answer control is cut off: {bounds}")
                        if bounds and control != card and not control.evaluate(
                            """e => { const r = e.getBoundingClientRect();
                            const hit = document.elementFromPoint(r.x+r.width/2, r.y+r.height/2);
                            return e.contains(hit); }"""
                        ):
                            failures.append("A waiting card button is clipped inside the Deck")
                    reply = card.get_by_role("textbox")
                    draft = reply.input_value()
                    reply.fill("Please verify the shelf total.")
                    expect(card.get_by_role("button", name="Send reply")).to_be_enabled()
                    reply.fill(draft)
                    continue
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
