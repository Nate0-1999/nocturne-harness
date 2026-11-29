"""SD-137: Chromium must keep every Spend column inside its module on the desktop Stage."""

import argparse
import os
from tempfile import TemporaryDirectory

from playwright.sync_api import sync_playwright


def check(port: int) -> None:
    with TemporaryDirectory(prefix="m8lq-spend-") as profile, sync_playwright() as playwright:
        browser = playwright.chromium.launch_persistent_context(
            profile,
            executable_path=os.environ.get("CHROMIUM_EXECUTABLE"),
            headless=True,
            viewport={"width": 1267, "height": 928},
        )
        try:
            page = browser.pages[0]
            page.goto(f"http://127.0.0.1:{port}/")
            module = page.locator('[data-rack-module="vitals"] iframe').first.content_frame
            table = module.locator(".spend-table > .spend-table__scroll > table")
            table.locator("tbody tr").first.wait_for(state="attached")
            bounds = table.evaluate("""table => {
              const right = Math.min(document.documentElement.clientWidth,
                table.parentElement.getBoundingClientRect().right)
              const cells = Array.from(table.rows).flatMap(row => Array.from(row.cells))
              const lastEdge = Math.max(...cells.map(cell => cell.getBoundingClientRect().right))
              const labels = [...table.querySelectorAll('tbody th button')]
              const wraps = labels.filter(button => {
                const walker = document.createTreeWalker(button, NodeFilter.SHOW_TEXT)
                const lines = []
                while (walker.nextNode()) {
                  const node = walker.currentNode
                  if (!node.textContent.trim()) continue
                  if (node.parentElement.closest('svg, [popover]')) continue
                  const range = document.createRange()
                  range.selectNodeContents(node)
                  for (const rect of range.getClientRects()) {
                    if (rect.height) lines.push(rect.top + rect.height / 2)
                  }
                }
                const halfLine = parseFloat(getComputedStyle(button).fontSize) / 2
                return Math.max(...lines) - Math.min(...lines) > halfLine
              }).length
              return {right, lastEdge, wraps, buttons: labels.length,
                rowHeight: labels[0]?.closest('tr').getBoundingClientRect().height,
                columns: table.rows[0].cells.length, rows: table.rows.length - 1}
            }""")
            print(bounds)
            assert bounds["lastEdge"] <= bounds["right"] + 1, "Spend columns exceed their module"
            assert bounds["buttons"] and not bounds["wraps"], "Spend disclosure wraps a second line"
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int, help="loopback port of a populated verification app")
    check(parser.parse_args().port)
