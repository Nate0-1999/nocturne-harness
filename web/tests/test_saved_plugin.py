"""Run against the built Stage and the project's installed Chromium."""

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright


def saved_plugin(version):
    return {
        "id": "plugin:saved-panel",
        "name": "Saved panel",
        "actions": ["rack.scope.get"],
        "streams": [],
        "html": """<button>Read scope</button><output>Waiting</output><script>
          addEventListener('message', function connect({source, data, ports}) {
            if (source !== parent || data.type !== 'nocturne.rack.connect' || !ports[0]) return
            removeEventListener('message', connect)
            const port = ports[0]
            let requests = 0
            port.onmessage = ({data: reply}) => {
              if (reply.type === 'response' && reply.request_id === 'scope-' + requests)
                document.querySelector('output').textContent =
                  data.theme + ' ' + (data.colorway?.label || 'ordinary') + ' ' + reply.request_id
            }
            const readScope = () => port.postMessage({
              type:'dispatch', request_id:'scope-' + ++requests,
              action:{type:'rack.scope.get', module_id:'plugin:saved-panel'}
            })
            document.querySelector('button').onclick = readScope
            readScope()
          })
          parent.postMessage({type:'nocturne.rack.ready', module_id:'plugin:saved-panel',
            version:VERSION}, '*')
        </script>""".replace("VERSION", json.dumps(version)),
    }


@pytest.mark.parametrize("version", ["1.0.0", 1])
def test_published_panel_keeps_its_original_port_across_appearance_changes(tmp_path, version):
    """SD-169 / ADR-018: a saved panel can keep its first port for the life of its document."""
    dist = Path(__file__).resolve().parents[1] / "dist"
    colorway = {
        "schema_version": 1,
        "id": "pressed-" + "1" * 16,
        "sha256": "1" * 64,
        "label": "Saved colorway",
        "tokens": {"--plate-ink": "#112233"},
    }
    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            tmp_path / "m8on-saved-panel",
            executable_path=os.getenv("CHROMIUM_EXECUTABLE"),
            headless=True,
            viewport={"width": 1440, "height": 1000},
        )
        page = context.pages[0]

        def serve(route):
            url = urlsplit(route.request.url)
            file = dist / (url.path.lstrip("/") or "index.html")
            if url.hostname in {"127.0.0.1", "rack.localhost"} and file.is_file():
                route.fulfill(path=file)
            else:
                route.abort()

        page.route("**/*", serve)
        page.add_init_script(
            "localStorage.setItem('osimos.colorways.v1', "
            + json.dumps(json.dumps([colorway]))
            + ")"
        )
        page.goto("http://127.0.0.1:41980")
        page.get_by_test_id("stage-library-toggle").click()
        page.get_by_label("Or paste plugin JSON").fill(json.dumps(saved_plugin(version)))
        page.get_by_role("button", name="Import plugin").click()
        page.get_by_role("button", name="Close stage library").click()
        panel = page.frame_locator('[data-testid="rack-plugin-frame-plugin:saved-panel"]')
        expect(panel.locator("output")).to_have_text("neo-noir ordinary scope-1")
        page.get_by_test_id("app-settings-toggle").click()
        theme = page.get_by_test_id("theme-control")
        for number, appearance in enumerate(("gold-lines", colorway["id"]), start=2):
            theme.select_option(appearance)
            expect(theme).to_have_value(appearance)
            panel.get_by_role("button", name="Read scope").dispatch_event("click")
            expect(panel.locator("output")).to_have_text(f"neo-noir ordinary scope-{number}")
        context.close()
