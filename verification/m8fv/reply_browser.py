"""Render the packaged modules on their real iframe bridge with controlled rack replies."""

import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright

parser = argparse.ArgumentParser()
parser.add_argument("--url", required=True)
parser.add_argument("--profile", required=True, type=Path)
parser.add_argument("--thread", help="A saved conversation with a two-step Symphony")
parser.add_argument("--run", help="The Symphony in that conversation")
args = parser.parse_args()
if bool(args.thread) != bool(args.run):
    parser.error("Supply --thread and --run together.")
host = args.url.rstrip("/")
stack = {
    "event_kind": "symphony_result",
    "state": "completed",
    "execution_kind": "supervised",
    "timeline": [],
    "launch": {"objective": "Review", "judge_charters": [], "authority": {"spend_wall_usd": "1"}},
    "attempts": [
        {
            "attempt_id": "attempt",
            "state": "completed",
            "cancellation": "none",
            "follow_ups": [],
            "partial_evidence": [],
            "memories_admitted": False,
        }
    ],
    "evidence": [{"queue_cards": [{"item_uid": "lesson"}]}],
}
threads = {
    t: {"messages": [{"role": "assistant", "events": [dict(stack, symphony_id=t)]}]}
    for t in ("first", "second")
}
scope = "ATTUNED"
snapshot = {"selectedThreadId": "first", "threads": threads, "catalog": [], "profileRuns": []}
observation = {
    "aggregate": {
        "model": "fixture",
        "used_tokens": 46,
        "context_tokens": 400,
        "threshold_tokens": 300,
        "categories": dict.fromkeys(("system", "history", "memory", "tools"), 0),
    }
}
checks = {}

with sync_playwright() as pw:
    context = pw.chromium.launch_persistent_context(
        args.profile, channel="chrome", headless=True, args=["--disable-background-networking"]
    )
    try:
        page = context.pages[0]
        page.goto(host)
        page.evaluate("document.open();document.write('<body></body>');document.close()")
        page.set_default_timeout(5000)

        def module(name, state, height=220, width=520):
            page.evaluate(
                Path(__file__).with_name("reply_bridge.js").read_text(),
                [name, state, scope, observation, height, width],
            )
            f = page.frame_locator("iframe")
            f.locator(".rack-remote").wait_for()
            return f

        f = module("profiler", dict(snapshot, selectedThreadId=None))
        checks["unattuned Profiler"] = (
            "Select a conversation to profile its agents." in f.locator("body").text_content()
        )
        f = module("conversation", snapshot)
        page.wait_for_function("window.loads===1")
        page.evaluate("window.rejectQueue()")
        f.get_by_text("Lesson count unavailable", exact=False).first.wait_for()
        page.wait_for_timeout(150)
        checks["one request on re-render"] = page.evaluate("window.loads===1")
        page.evaluate(
            "s=>port.postMessage({type:'snapshot', snapshot:s})",
            dict(snapshot, selectedThreadId="second"),
        )
        page.wait_for_function("window.loads===2")
        checks["other thread pending"] = (
            "unavailable" not in f.locator(".symphony-deck__header").inner_text()
        )
        for width, height in [(520, 180), (390, 160), (390, 49)]:
            f = module("context_bars", snapshot, height, width)
            f.get_by_label("Context run").select_option("first")
            f.get_by_label("Context source").wait_for()
            item = f.locator(
                ".context-bars__header strong" if height < 120 else ".context-bars__note"
            )
            item.wait_for(state="attached")
            reached = False
            for _ in range(5):
                page.mouse.move(width - 18, height - 5)
                page.mouse.wheel(0, 1200)
                page.wait_for_timeout(160)
                reached = item.evaluate("""e=>{
                  const r=e.getBoundingClientRect(), y=Math.min(innerHeight-1,r.bottom-1);
                  return r.height>0 && r.bottom<=innerHeight+1 && y>=r.top
                    && e.contains(document.elementFromPoint(r.left+1,y))
                }""")
                if reached:
                    break
            checks[f"context content reachable {width}x{height}"] = reached
        scope = "GLOBAL"
        f = module("context_bars", snapshot)
        page.wait_for_timeout(150)
        checks["Everything runs"] = set(
            f.get_by_label("Context run").locator("option").evaluate_all("es=>es.map(e=>e.value)")
        ) >= {"first", "second"}
        scope = "ATTUNED"
        delegated = {
            "event_kind": "worker_return",
            "worker_id": "delegate",
            "context_observation": observation,
        }
        threads["first"]["messages"][0]["events"].append(delegated)
        f = module("context_bars", snapshot)
        choices = f.get_by_label("Context run")
        checks["ordinary delegate"] = choices.locator('option[value="delegate"]').count() > 0
        if checks["ordinary delegate"]:
            choices.select_option("delegate")
            checks["ordinary delegate"] = "46 / 400" in f.locator("section").inner_text()
        scope = "GLOBAL"
        f = module("farm", snapshot, 600)
        f.get_by_label("Farm look").select_option("explorer")
        f.locator(".farm-explorer__agents").wait_for()
        checks["Explorer badge"] = "Reviewer · fail · 12345678" in f.locator(
            ".farm-explorer__agents"
        ).get_attribute("aria-label")
        f.get_by_role("button", name="Reviewer").press("Enter")
        f.locator(".work-viz__readout").get_by_text("Reviewer", exact=False).wait_for()
        checks["focused agent"] = (
            "Reviewer · fail · 12345678" in f.locator(".work-viz__readout").inner_text()
        )
        if args.thread:
            # Use the actual Stage host to exercise its projection into the module frame.
            page.goto(host)
            rail = page.frame_locator('[data-rack-module="threads"] iframe').first
            rail.locator(f'[data-thread-id="{args.thread}"] .thread-item__select').press("Enter")
            page.evaluate("""()=>{
              const key='nocturne.stage.layout.v5', layout=JSON.parse(localStorage[key]);
              const layer=layout.layers.find(item=>item.layer_id===layout.active_layer_id);
              layer.modules=['context_bars','threads'].map((id,i)=>({
                instance_id:id,module_id:id,x:i*13,y:0,width:12,height:8
              }));
              layout.scopes.context_bars='ATTUNED';
              localStorage[key]=JSON.stringify(layout)
            }""")
            page.reload()
            bars = page.frame_locator('[data-rack-module="context_bars"] iframe').first
            bars.locator(".context-bars").wait_for()
            checks["Channel Stack offers selected Symphony"] = (
                bars.get_by_label("Context run").locator(f'option[value="{args.run}"]').count() == 1
            )
        for key, ok in checks.items():
            print(f"{key}: {'PASS' if ok else 'FAIL'}")
        assert all(checks.values()), [key for key, ok in checks.items() if not ok]
    finally:
        context.close()
