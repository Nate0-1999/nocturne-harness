"""Exercise a Symphony request, field edit and signature on an installed disposable project."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

root = Path(os.environ["M8SE_WALK_DIR"]).resolve()
surface = sys.argv[1]
folder = root / "captures"
folder.mkdir(exist_ok=True)
name = "NOTE.txt" if surface == "conversation" else "LABEL.txt"
word = "Cedar" if surface == "conversation" else "Willow"
request = (
    f"Let's compare two attempts with a panel of judges. Please open the plan for this work: "
    f"write {name} containing exactly {word} followed by one newline, for a predictable "
    "project marker. The reason for parallel work is to compare two independent implementations "
    "of the byte contract. "
    f"Use one search step: create the marker; done when its bytes match. "
    "The motivation judge checks the requested marker exists, implementation checks the exact "
    f"bytes, performance measures its byte count ({len(word) + 1}). The required evidence "
    "for each judge is the file diff for " + name + ". "
    "if equally good choose the first attempt. Limits: two attempts, one round, depth one, "
    "one child per attempt, five minutes, total $0.24. I want to review the draft."
)


def payment():
    if re.search(
        r'HTTP/\d\.\d[" ]+402\b|Payment Required|insufficient credits',
        (root / "candidate-service.log").read_text(errors="replace"),
        re.I,
    ):
        raise RuntimeError("Payment refused; stop.")


with sync_playwright() as pw:
    binary = next(
        (root / "home/tools/playwright-1.62.0").glob(
            "chromium_headless_shell-*/chrome-headless-shell-mac-*/chrome-headless-shell"
        )
    )
    c = pw.chromium.launch_persistent_context(
        root / f"m8se-proof-{surface}",
        executable_path=binary,
        headless=True,
        viewport={"width": 1267, "height": 928},
        args=["--disable-background-networking", "--disable-sync", "--no-first-run"],
    )
    try:
        p = c.pages[0]
        p.goto("http://127.0.0.1:19379")
        p.get_by_test_id("t3-module-frame").wait_for(timeout=90000)
        p.wait_for_timeout(800)
        if surface == "conversation":
            recall = p.get_by_role("navigation", name="Off-screen modules").get_by_role(
                "button", name="Conversation"
            )
            if recall.is_visible():
                recall.click()
            chat = next(f for f in p.frames if f.get_by_label("Orchestration mode").count())
            prior = chat.get_by_test_id("symphony-deliberation").count()
            if "resume" in sys.argv:
                prior -= 1
            else:
                chat.get_by_test_id("composer").fill(request)
                chat.get_by_role("button", name="Send", exact=True).click()
            place = chat
        else:
            frame = p.frame_locator("[data-testid=t3-module-frame]")
            if "resume" in sys.argv:
                prior = 0
            else:
                new = frame.get_by_role("button", name=re.compile("^New thread in"))
                if not new.count():
                    frame.get_by_role(
                        "button", name=re.compile("Toggle.*sidebar", re.I)
                    ).first.press("Enter")
                new.first.press("Enter")
                p.wait_for_timeout(900)
                editor = frame.locator("[contenteditable=true]:visible").last
                if not editor.count():
                    frame.get_by_role("button", name="Expand composer").press("Enter")
                prior = 0  # T3 created a fresh thread; the previous module may still be switching.
                editor.fill(request)
                frame.get_by_role(
                    "button",
                    name=re.compile(
                        "^(Submit message|Send message|Queue message|Steer message)$", re.I
                    ),
                ).last.press("Space")
            place = p.locator("[data-testid=t3-module-crossing]")
        print("Requested draft from", surface, flush=True)
        end = time.monotonic() + 140
        while time.monotonic() < end:
            payment()
            cards = place.get_by_test_id("symphony-deliberation")
            if (
                cards.count() > prior
                and name in cards.last.get_by_label("Desired outcome").input_value()
            ):
                break
            for frame in p.frames:
                proceed = frame.get_by_role("button", name="Continue", exact=True)
                if proceed.count() and proceed.first.is_visible():
                    proceed.first.click()
            p.wait_for_timeout(500)
        assert place.get_by_test_id("symphony-deliberation").count() > prior, "No new card"
        card = place.get_by_test_id("symphony-deliberation").last
        outcome = card.get_by_label("Desired outcome")
        assert name in outcome.input_value(timeout=5000), "Filled draft missing"
        fields = card.locator("input,textarea").evaluate_all(
            "els=>els.map(e=>({label:e.closest('label')?.innerText,"
            "value:e.type==='checkbox'?e.checked:e.value}))"
        )
        (folder / f"{surface}-draft.json").write_text(json.dumps(fields, indent=2))
        assert not card.get_by_role("button", name="Sign & run Symphony").is_enabled()
        assert card.get_by_label("Attempts", exact=True).input_value() == "2"
        assert card.get_by_label("Rounds", exact=False).first.input_value() == "1"
        assert card.get_by_label("Precalculated metric").input_value().strip()
        why = card.get_by_label("Why this deserves a Symphony")
        if not why.input_value():
            why.fill("Compare the two implementations against the exact byte contract.")
        else:
            outcome.fill(outcome.input_value() + " Keep the final newline.")
        outcome.scroll_into_view_if_needed()
        p.mouse.move(0, 0)
        p.screenshot(path=folder / f"{surface}-draft-1267.png")
        if surface == "t3":
            p.set_viewport_size({"width": 390, "height": 844})
            p.get_by_role("button", name="Fit T3 to the window").click()
            outcome.scroll_into_view_if_needed()
            p.mouse.move(0, 0)
            p.screenshot(path=folder / "t3-draft-390.png")
            p.get_by_role("button", name="Minimize T3 to its module").click()
            p.set_viewport_size({"width": 1267, "height": 928})
        sign = card.get_by_role("checkbox", name=re.compile("I authorize"))
        assert not subprocess.check_output(
            ["git", "-C", root / "project", "status", "--porcelain"]
        ), "A planning turn changed the workspace"
        prior_results = place.get_by_test_id("symphony-result").count()
        sign.check()
        card.get_by_role("button", name="Sign & run Symphony", exact=True).click()
        print("Signed from", surface, flush=True)
        end = time.monotonic() + 360
        while time.monotonic() < end:
            payment()
            if place.get_by_test_id("symphony-result").count() > prior_results:
                break
            blocked = place.get_by_test_id("symphony-status").filter(has_text="Blocked")
            if blocked.count():
                raise RuntimeError(blocked.last.inner_text()[:500])
            p.wait_for_timeout(850)
        card = place.get_by_test_id("symphony-result").last
        if surface == "t3" and card.count():
            place.get_by_text("Symphony result", exact=True).last.click()
        card.wait_for(timeout=5000)
        assert name in card.inner_text()
        card.scroll_into_view_if_needed()
        p.screenshot(path=folder / f"{surface}-result-1267.png")
        print(card.inner_text(), flush=True)
    except Exception:
        p.screenshot(path=folder / f"{surface}-last.png")
        raise
    finally:
        c.close()
