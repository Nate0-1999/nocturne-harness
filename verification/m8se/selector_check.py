"""Exercise the picker and a mention through the installed Conversation."""

import json
import os
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from harness.transcript import TranscriptJournal

root = Path(os.environ["M8SE_WALK_DIR"]).resolve()
journal = TranscriptJournal(root / "home/transcripts")


def records():
    return [
        m for entry in journal.catalog() for m in journal.current_thread(entry.thread_id).messages
    ]


def drafts():
    return {
        e["draft_id"]
        for m in records()
        for e in m.get("events", [])
        if e.get("event_kind") == "symphony_deliberation"
    }


with sync_playwright() as pw:
    binary = next(
        (root / "home/tools/playwright-1.62.0").glob(
            "chromium_headless_shell-*/chrome-headless-shell-mac-*/chrome-headless-shell"
        )
    )
    c = pw.chromium.launch_persistent_context(
        root / "m8se-selection",
        executable_path=binary,
        headless=True,
        viewport={"width": 1267, "height": 928},
        args=["--disable-background-networking", "--disable-sync", "--no-first-run"],
    )
    try:
        p = c.pages[0]
        sent = []

        def monitor(ws):
            ws.on(
                "framesent",
                lambda msg: (
                    sent.append(json.loads(msg).get("type"))
                    if isinstance(msg, str) and msg.startswith("{")
                    else None
                ),
            )

        p.on("websocket", monitor)
        p.goto("http://127.0.0.1:19379")
        recall = p.get_by_role("navigation", name="Off-screen modules").get_by_role(
            "button", name="Conversation"
        )
        recall.click(timeout=30000)
        chat = next(f for f in p.frames if f.get_by_label("Orchestration mode").count())
        before = drafts()
        existing = {m["message_id"] for m in records()}
        mention = "What do people mean by “take this to a symphony”? I only want a definition."
        chat.get_by_test_id("composer").fill(mention)
        chat.get_by_role("button", name="Send", exact=True).click()
        end = time.monotonic() + 90
        while time.monotonic() < end:
            ms = records()
            source = next(
                (
                    m
                    for m in reversed(ms)
                    if m["message_id"] not in existing
                    and m.get("content") == mention
                    and m["role"] == "user"
                ),
                {},
            )
            reply = next(
                (
                    m
                    for m in ms
                    if m["role"] == "assistant"
                    and m.get("run_id") == source.get("run_id")
                    and not m.get("partial", True)
                    and m.get("content")
                ),
                None,
            )
            if reply:
                break
            p.wait_for_timeout(400)
        assert reply and drafts() == before
        chat.get_by_label("Orchestration mode").select_option("Symphony")
        sent.clear()
        with p.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/symphony/draft")
        ) as response:
            chat.get_by_role("button", name="Compose Symphony").click()
        assert response.value.ok
        for _ in range(35):
            if drafts() - before:
                break
            p.wait_for_timeout(150)
        assert len(drafts() - before) == 1 and "prompt.submit" not in sent
        assert (
            not chat.get_by_test_id("symphony-deliberation")
            .last.get_by_role("button", name="Sign & run Symphony")
            .is_enabled()
        )
        print(
            json.dumps(
                dict(
                    mention=mention,
                    answer=reply["content"],
                    drafts_from_mention=0,
                    picker_post_status=response.value.status,
                    picker_sent_prompt=False,
                    picker_opened_unsigned_drafts=1,
                ),
                indent=2,
            )
        )
    finally:
        c.close()
