/** SD-137: every off-screen instrument must remain reachable on the populated desktop. */
import assert from 'node:assert/strict'
import {
  activeStageLayer, cloneFactoryStageLayout, moveStageModule, removeStageModule,
  resizeStageModule, restoreStageModule, STAGE_LAYOUT_STORAGE_KEY,
} from '../../web/src/stageLayout.ts'

export function footerDesk() {
  let layout = cloneFactoryStageLayout()
  for (const id of ['jobs', 'security', 'profiler', 'farm', 'roots', 'recipe', 'injection_console', 'palace_nebula']) {
    layout = restoreStageModule(layout, id)
  }
  for (const id of ['threads', 'memory', 'context_bars', 'palace_queue']) {
    layout = removeStageModule(layout, id)
  }
  layout = moveStageModule(layout, 'vitals', 40, 30)
  layout = moveStageModule(layout, 'palace_state', 65, 30)
  layout = resizeStageModule(layout, 'vitals', 24, 17, 'se')
  layout = resizeStageModule(layout, 'palace_state', 10, 17, 'se')
  activeStageLayer(layout).camera = { x: -1336, y: -555, zoom: 0.72 }
  return layout
}

export async function checkStageFooter(page, url) {
  await page.setViewportSize({ width: 1267, height: 928 })
  await page.addInitScript(([key, layout]) => {
    if (window === top) localStorage.setItem(key, JSON.stringify(layout))
  },
    [STAGE_LAYOUT_STORAGE_KEY, footerDesk()])
  await page.goto(url)
  const nav = page.getByRole('navigation', { name: 'Off-screen modules' })
  await nav.getByRole('button').nth(9).waitFor()
  const toggle = page.getByTestId('spend-strip-toggle')
  for (const expanded of [false, true]) {
    if (expanded) await toggle.click()
    assert.equal(await toggle.getAttribute('aria-expanded'), String(expanded))
    const buttons = await nav.getByRole('button').all()
    assert.equal(buttons.length, 10)
    const stage = await page.getByTestId('stage-viewport').boundingBox()
    const bar = await nav.boundingBox()
    assert.ok(stage.y + stage.height <= bar.y, 'recall bar covers the clipped Stage')
    const frames = await page.locator('.stage-viewport .rack-module').evaluateAll(modules =>
      modules.map(module => module.getBoundingClientRect().toJSON()))
    for (const button of buttons) {
      const box = await button.boundingBox()
      assert.ok(box && box.width > 0 && box.height > 0 &&
        box.x >= Math.max(0, bar.x) && box.x + box.width <= Math.min(1267, bar.x + bar.width) &&
        box.y >= bar.y && box.y + box.height <= Math.min(928, bar.y + bar.height),
      'clipped recall button: ' + await button.textContent())
      assert.ok(frames.every(frame => box.x >= frame.right || box.x + box.width <= frame.left ||
        box.y >= frame.bottom || box.y + box.height <= frame.top), 'recall button intersects a module frame')
    }
  }
  const strip = page.frameLocator('.rack-stage-strip iframe')
  const graphs = strip.locator('.spend-lines__graphs')
  await graphs.waitFor()
  assert.ok(await graphs.evaluate(el => [...el.children].every(graph => {
    const r = graph.getBoundingClientRect()
    return r.width > 0 && r.height > 0 && r.left >= 0 && r.top >= 0 &&
      r.right <= innerWidth && r.bottom <= innerHeight
  })), 'expanded Spend graphs exceed their frame')
}
