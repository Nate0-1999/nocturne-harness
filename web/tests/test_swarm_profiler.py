"""Run with pytest against the rebuilt web/dist and the project's Chromium installation."""

import os
import sqlite3
from pathlib import Path
from urllib.parse import urlparse

import pytest
from playwright.sync_api import expect, sync_playwright

from harness.swarm import SwarmRequest
from harness.swarm_trace import compare, settle
from harness.transcript import TranscriptJournal
from harness.visualization import agent_profile

DIST = Path(__file__).resolve().parents[1] / "dist"
HOST = "http://127.0.0.1:41980"
FRAME = "http://rack.localhost:41980"
HOST_PAGE = """<script>
onmessage = e => {
  if (e.data.type !== 'nocturne.rack.ready') return
  const channel = new MessageChannel()
  channel.port1.onmessage = async ({data: {request_id, request}}) => {
    try {
      const data = await window.answer(request)
      channel.port1.postMessage({type:'response', request_id, result:{data}})
    } catch {
      channel.port1.postMessage({type:'error', request_id, error:'Unavailable'})
    }
  }
  e.source.postMessage({type:'nocturne.rack.connect', manifest:{id:'profiler'},
    theme:'plate', colorway:null, snapshot:{selectedThreadId:'notes'}, selection:null},
    e.origin,[channel.port2])
}
</script><iframe style="width:90vw;height:90vh"
src="http://rack.localhost:41980/?rack_module=profiler&rack_host=http://127.0.0.1:41980"></iframe>"""


@pytest.mark.parametrize("action", ["stray", "moved", "hidden", "close", "offline"])
def test_rendered_request_proof_and_controls(tmp_path, action):
    """A-093: actual chart elements, the proof service and the Close control govern the display."""
    journal = TranscriptJournal(tmp_path / "journal")
    run = {
        "thread_id": "notes",
        "run_id": "meeting",
        "state": "failed",
        "request": {"sender": "local"},
    }
    req = SwarmRequest(run, journal)
    req.edge(req.root, "request", "start")
    settle(journal, "notes", req.root, "failed")
    offline = False

    def answer(request):
        if proof := request.get("proof"):
            if offline:
                raise ValueError("Request records are unavailable.")
            return compare(
                lambda: sqlite3.connect(":memory:"),
                journal,
                "notes",
                run,
                proof["position"],
                proof["marks"],
            )
        return agent_profile(journal, tmp_path, {}, "notes", request.get("run_id"))

    with sync_playwright() as pw:
        browser = pw.chromium.launch_persistent_context(
            tmp_path / "m8wa-profiler",
            executable_path=os.getenv("CHROMIUM_EXECUTABLE"),
            headless=True,
        )
        page = browser.pages[0]
        page.route(
            "**/*",
            lambda route: (
                route.fulfill(body=HOST_PAGE, content_type="text/html")
                if route.request.url == HOST + "/"
                else route.fulfill(
                    path=DIST / (urlparse(route.request.url).path.lstrip("/") or "index.html")
                )
                if route.request.url.startswith(FRAME + "/")
                else route.abort()
            ),
        )
        page.expose_function("answer", answer)
        page.goto(HOST)
        frame = page.frame_locator("iframe")
        status = frame.get_by_role("status")
        verified = "1 recorded · 1 bars · 0 differences · Verified"
        expect(status).to_have_text(verified)
        bar = frame.locator(".profiler-bar").first
        if action == "close":
            frame.locator('[data-tooltip="Close"]').click()
            expect(frame.get_by_test_id("profiler-chart")).to_have_count(0)
            frame.get_by_test_id("profiler-run").click()
            expect(status).to_have_text(verified)
        elif action == "offline":
            offline = True
            bar.evaluate("e => e.title += '!'")
            expect(status).to_have_text("Proof unavailable.")
        elif action == "stray":
            bar.evaluate("""e => { const extra = document.createElement('span')
                extra.className = 'profiler-bar'; extra.style.width = '12px'
                e.parentElement.append(extra) }""")
            expect(status).to_contain_text("2 bars")
            expect(status).to_contain_text("Unverified")
        else:
            bar.evaluate(
                "e => e.style." + ("left = '30px'" if action == "moved" else "display = 'none'")
            )
            expect(status).to_have_text("1 recorded · 1 bars · 1 differences · Unverified")
        browser.close()
