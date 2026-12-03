/** PLAN M2ST4 and SPEC B.6 r12 keep the complete rendered Rack sweep standing. */

import { createRequire } from 'node:module'
import { mkdir, writeFile } from 'node:fs/promises'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { auditLayout, LAYOUT_SWEEP_WIDTHS } from '../../web/src/layoutAudit.ts'

const requireFromWeb = createRequire(new URL('../../web/package.json', import.meta.url))
const { chromium } = requireFromWeb('playwright-core')
const args = process.argv.slice(2)
const evidenceDir = parseOutputDir(args)
const baseUrl = parseBaseUrl(args)
const widths = parseWidths(args)
const browser = await chromium.launch({ channel: 'chrome', headless: true })
const context = await browser.newContext({ viewport: { width: 1280, height: 900 } })
const page = await context.newPage()
const consoleProblems = []
const pageErrors = []
const evidence = {
  base_url: baseUrl,
  widths,
  data_bearing: null,
  states: [],
  console_problems: consoleProblems,
  page_errors: pageErrors,
}

page.on('console', (message) => {
  if (message.type() === 'error') consoleProblems.push(message.text())
})
page.on('pageerror', (error) => pageErrors.push(error.message))

await page.addInitScript(installCanvasTextAudit)

try {
  await mkdir(evidenceDir, { recursive: true })
  await page.goto(baseUrl, { waitUntil: 'domcontentloaded' })
  await waitForRack(page)
  evidence.data_bearing = await assertDataBearingState(page)

  for (const width of widths) {
    // M8TS: each width is swept from a fresh Stage. A tap at one width (the phone's Threads
    // button) makes the arrangement the owner's, and it would be carried to the next width.
    await page.evaluate(() => {
      for (const key of Object.keys(localStorage)) if (key.startsWith('nocturne.stage.')) localStorage.removeItem(key)
    })
    await page.reload({ waitUntil: 'domcontentloaded' })
    await waitForRack(page)
    await page.setViewportSize({ width, height: width < 768 ? 844 : 900 })
    await waitForSavedFrame(page)
    await resetRack(page)
    evidence.states.push(await assertCleanState(page, width, 'factory'))
    await openModule(page, 'model_device')
    evidence.states.push(await assertCleanState(page, width, 'model_device'))
    await resetRack(page)

    if (width === 390) {
      await checkResultReview(browser, '')
      await checkResultReview(browser, 'Commit your work before bringing in this result.')
      await headerFrame(page).getByRole('button', { name: 'Threads' })
        .evaluate((element) => element.click())
      evidence.states.push(await assertCleanState(page, width, 'threads-drawer'))
      await page.screenshot({
        path: join(evidenceDir, '02-thread-title-mobile-390x844.png'),
      })
      await resetRack(page)
    }
    if (width === 1280) {
      await page.screenshot({
        path: join(evidenceDir, '01-fixed-desktop-1280x900.png'),
      })
    }
    if (width === 1920) {
      await page.screenshot({
        path: join(evidenceDir, '03-ultrawide-1920x900.png'),
      })
    }

    for (const moduleId of ['palace_queue', 'memory_graph', 'injection_console', 'thread_end']) {
      await openModule(page, moduleId)
      evidence.states.push(await assertCleanState(page, width, moduleId))
      await resetRack(page)
    }
  }

  if (consoleProblems.length !== 0 || pageErrors.length !== 0) {
    throw new Error(`browser diagnostics were not clean: ${JSON.stringify({ consoleProblems, pageErrors })}`)
  }
  await writeFile(
    join(evidenceDir, 'rendered-sweep.json'),
    `${JSON.stringify(evidence, null, 2)}\n`,
    'utf8',
  )
  console.log(`M2UX1 rendered sweep PASS: ${evidence.states.length} states`)
} finally {
  await context.close()
  await browser.close()
}

// M8SB: opening review must expose the decision above the bottom strip, without a swipe.
async function checkResultReview(browser, message) {
  const phone = await browser.newPage({ viewport: { width: 390, height: 844 }, hasTouch: true })
  const id = '01M8SBAAAAAAAAAAAAAAAAAAAA'
  const completed = {
    event_kind: 'symphony_state', state: 'completed', execution_kind: 'supervised', symphony_id: id,
    launch: { objective: 'Review the release notes', judge_charters: [], authority: { spend_wall_usd: '1' } },
    attempts: [{ attempt_id: 'worker', state: 'completed', cancellation: 'none',
      memories_admitted: false, follow_ups: [], partial_evidence: [] }],
    timeline: [],
  }
  await phone.routeWebSocket('**/ws', (socket) => {
    socket.connectToServer().onMessage((raw) => {
      const event = JSON.parse(raw)
      if (event.type === 'thread.snapshot' && Array.isArray(event.payload.messages)) {
        event.payload.messages.push({
          role: 'assistant', message_id: id, run_id: id, content: '', thinking: '', partial: false,
          events: [completed],
        })
      }
      socket.send(JSON.stringify(event))
    })
  })
  await phone.route('**/v1/symphonies/*/result', route => route.fulfill({ json: {
    review: { project: '/project', branch: 'main', head: '1'.repeat(40), commit: '2'.repeat(40) },
    files: Array.from({ length: 12 }, (_, i) => `note-${i}.md | 1 +`).join('\n'), message,
  } }))
  try {
    await phone.goto(baseUrl)
    await waitForRack(phone)
    // At native phone zoom, a touch inside the iframe lands on the same CSS pixel as its label.
    await phone.getByRole('button', { name: 'Zoom out', exact: true }).tap()
    const recall = phone.getByRole('navigation', { name: 'Off-screen modules' })
      .getByRole('button', { name: 'Conversation', exact: true })
    await recall.tap()
    await phone.getByRole('button', { name: 'Deck', exact: true }).first().tap()
    const result = frame(phone, 'conversation').getByRole('region', { name: 'Project result' })
    const review = result.getByRole('button', { name: 'Review result for project' })
    await review.tap()
    if (message) {
      await fullyInView(result.getByRole('status').filter({ hasText: message }))
    } else {
      await fullyInView(result.getByText('Bring the judged result into', { exact: false }))
      await fullyInView(result.getByRole('button', { name: 'Yes, bring in result' }))
      await fullyInView(result.getByRole('button', { name: 'No, keep on branch' }))
    }
  } finally {
    await phone.close()
  }
}

async function fullyInView(item) {
  await item.evaluate(el => new Promise((resolve, reject) => {
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.intersectionRatio >= 0.99) {
        clearTimeout(timeout)
        observer.disconnect()
        resolve()
      }
    }, { threshold: 0.99 })
    const timeout = setTimeout(() => {
      observer.disconnect()
      reject(new Error(`Result review clipped: ${el.textContent}`))
    }, 3000)
    observer.observe(el)
  }))
}

async function waitForRack(targetPage) {
  await headerFrame(targetPage).getByTestId('connection').getByText('Palace ready').waitFor({ state: 'attached' })
  await targetPage.getByTestId('stage-viewport').waitFor()
}

// The Stage re-frames for a new width a frame later and saves the layout after that. A reload
// in between keeps the automatic-frame marker without its layout, and the old zoom sticks.
async function waitForSavedFrame(targetPage) {
  await targetPage.evaluate(() => new Promise((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(resolve))
  }))
  await targetPage.waitForFunction(() => {
    const saved = JSON.parse(localStorage.getItem('nocturne.stage.layout.v5') ?? 'null')
    const layer = saved?.layers.find((candidate) => candidate.layer_id === saved.active_layer_id)
    const shown = /translate\((-?[\d.]+)px, (-?[\d.]+)px\) scale\(([\d.]+)\)/u.exec(
      document.querySelector('[data-testid="stage-canvas"]')?.style.transform ?? '',
    )
    return layer !== undefined && shown !== null &&
      Number(shown[1]) === layer.camera.x && Number(shown[2]) === layer.camera.y &&
      Math.abs(Number(shown[3]) - layer.camera.zoom) < 0.001
  })
}

async function resetRack(targetPage) {
  await targetPage.reload({ waitUntil: 'domcontentloaded' })
  await waitForRack(targetPage)
  const workTab = targetPage.getByRole('tab', { name: 'Work' })
  if ((await workTab.getAttribute('aria-selected')) !== 'true') {
    await workTab.click()
    await targetPage.reload({ waitUntil: 'domcontentloaded' })
    await waitForRack(targetPage)
  }
}

async function openModule(targetPage, moduleId) {
  if (moduleId === 'palace_queue') {
    await targetPage.getByTestId('rack-plugin-frame-palace_queue').waitFor({ state: 'attached' })
    await targetPage.locator('[data-rack-module="palace_queue"]')
      .getByText('Memory Ingest', { exact: true })
      .waitFor({ state: 'attached' })
    if (await headerFrame(targetPage).getByRole('button', { name: 'Palace queue' }).count() !== 0) {
      throw new Error('Memory Ingest must not return to the header')
    }
  } else if (moduleId === 'memory_graph') {
    await targetPage.getByRole('tab', { name: 'Graph' }).click()
  } else if (moduleId === 'injection_console') {
    await targetPage.getByRole('tab', { name: 'Injection' }).click()
  } else if (moduleId === 'model_device') {
    const conversation = frame(targetPage, 'conversation')
    if (targetPage.viewportSize().width <= 480) {
      await conversation.locator('.chat-setup > summary').evaluate((summary) => summary.click())
    }
    const modelControl = conversation.locator('button[aria-label^="Active model:"]')
    await modelControl.waitFor()
    await modelControl.evaluate((element) => element.click())
    // SD-101: the box opens the pinned-model list; its last row opens the device.
    const deviceRow = frame(targetPage, 'conversation').getByTestId('model-switch-device')
    await deviceRow.waitFor()
    await deviceRow.evaluate((element) => element.click())
  } else if (moduleId === 'thread_end') {
    await frame(targetPage, 'threads').locator('.thread-item--selected')
      .getByRole('button', { name: /^Archive / })
      .evaluate((element) => element.click())
    // M8UX (SD-096 d): archiving asks first.
    await frame(targetPage, 'threads').locator('.thread-item--selected')
      .getByRole('button', { name: 'Yes', exact: true })
      .evaluate((element) => element.click())
  }
  if (targetPage.viewportSize().width <= 480) {
    const name = { palace_queue: 'Memory Ingest', memory_graph: 'Memory Graph', injection_console: 'Injection Console' }[moduleId]
    if (name) {
      const recall = targetPage.getByRole('navigation', { name: 'Off-screen modules' }).getByRole('button', { name, exact: true })
      if (await recall.count()) await recall.click()
    }
  }
  await targetPage.getByTestId(`rack-plugin-frame-${moduleId}`).waitFor()
}

async function assertCleanState(targetPage, width, state) {
  console.log(`M2UX1 audit ${width}px ${state}`)
  const nodes = await collectNodes(targetPage)
  const result = auditLayout(nodes)
  if (
    result.collisions.length !== 0 ||
    result.clipped.length !== 0 ||
    result.text_collisions.length !== 0
  ) {
    throw new Error(JSON.stringify({
      width,
      state,
      collisions: result.collisions.map((item) => ({
        first: `${item.first.scope}:${item.first.label}`,
        second: `${item.second.scope}:${item.second.label}`,
        width: item.overlap_width,
        height: item.overlap_height,
      })),
      clipped: result.clipped.map((item) => `${item.scope}:${item.label}`),
      text_collisions: result.text_collisions.map((item) => ({
        first: `${item.first.scope}:${item.first.label}`,
        second: `${item.second.scope}:${item.second.label}`,
        width: item.overlap_width,
        height: item.overlap_height,
      })),
    }, null, 2))
  }
  return { width, state, interactive: nodes.filter((node) => node.interactive).length, text: nodes.length }
}

async function collectNodes(targetPage) {
  const nodes = await collectDocumentNodes(targetPage, 'shell', 0, 0)
  for (const childFrame of targetPage.frames().filter((candidate) => candidate !== targetPage.mainFrame())) {
    // A module frame removed between the listing and this call has no layout to audit.
    const frameElement = await childFrame.frameElement().catch((error) => {
      if (childFrame.isDetached()) return null
      throw error
    })
    if (frameElement === null) continue
    const box = await frameElement.boundingBox()
    const inert = await frameElement.evaluate((element) => Boolean(element.closest('[inert]')))
    if (box === null || inert) continue
    const behindOverlay = await frameElement.evaluate(element => {
      const box = element.getBoundingClientRect()
      return !element.closest('.rack-overlay-module') && [box.left + 1, box.right - 1].every(x =>
        [box.top + 1, box.bottom - 1].every(y => document.elementFromPoint(x, y)?.closest('.rack-overlay-module')))
    })
    if (behindOverlay) continue
    const frameSize = await frameElement.evaluate((element) => ({
      width: element.clientWidth,
      height: element.clientHeight,
      stage: innerWidth <= 480 ? element.closest('.stage-viewport:not(.stage-viewport--sheet)')?.getBoundingClientRect().toJSON() : null,
    }))
    // F084: an attached iframe can still be between documents during module navigation.
    const source = await frameElement.getAttribute('src')
    if (source) {
      const moduleId = new URL(source).searchParams.get('rack_module')
      await childFrame.waitForURL((url) => url.searchParams.get('rack_module') === moduleId, {
        waitUntil: 'domcontentloaded',
      })
    }
    const url = new URL(childFrame.url())
    const scope = url.searchParams.get('rack_module') ?? 'unknown-module'
    nodes.push(...await collectDocumentNodes(
      childFrame,
      scope,
      box.x,
      box.y,
      frameSize.width > 0 ? box.width / frameSize.width : 1,
      frameSize.height > 0 ? box.height / frameSize.height : 1,
      frameSize.stage,
    ))
  }
  nodes.push(...await collectCanvasTextNodes(targetPage))
  return nodes
}

async function collectDocumentNodes(target, scope, offsetX, offsetY, scaleX = 1, scaleY = 1, stage = null) {
  return target.locator('body').evaluate((body, options) => {
    const interactiveSelector = [
      'a[href]',
      'button:not(:disabled)',
      'input:not([type="hidden"]):not(:disabled)',
      'select:not(:disabled)',
      'textarea:not(:disabled)',
      'summary',
      '[tabindex]:not([tabindex="-1"])',
    ].join(',')
    const visible = (element) => {
      const style = getComputedStyle(element)
      const rect = element.getBoundingClientRect()
      // Closed details can retain layout rectangles while Chromium skips painting their contents.
      return element.checkVisibility() && style.display !== 'none' && style.visibility !== 'hidden' && Number(style.opacity) !== 0 &&
        rect.width > 0 && rect.height > 0 && rect.right > 0 && rect.bottom > 0 &&
        rect.left < innerWidth && rect.top < innerHeight &&
        element.closest('.visually-hidden') === null &&
        element.closest('[aria-hidden="true"], [inert]') === null
    }
    const candidates = [...body.querySelectorAll('*')].filter((element) => {
      const directText = [...element.childNodes].some(
        (node) => node.nodeType === Node.TEXT_NODE && (node.textContent ?? '').trim() !== '',
      )
      return element.matches(interactiveSelector) || directText
    })
    const visualSurfaces = [...body.querySelectorAll('svg')]
    const clippedRect = (element) => {
      const raw = element.getBoundingClientRect()
      let left = Math.max(raw.left, 0)
      let top = Math.max(raw.top, 0)
      let right = Math.min(raw.right, innerWidth)
      let bottom = Math.min(raw.bottom, innerHeight)
      // The host clips module iframes at the Stage edge, above the phone recall and Spend rows.
      if (options.stage) {
        left = Math.max(left, (options.stage.left - options.offsetX) / options.scaleX)
        top = Math.max(top, (options.stage.top - options.offsetY) / options.scaleY)
        right = Math.min(right, (options.stage.right - options.offsetX) / options.scaleX)
        bottom = Math.min(bottom, (options.stage.bottom - options.offsetY) / options.scaleY)
      }
      for (let ancestor = element.parentElement; ancestor !== null; ancestor = ancestor.parentElement) {
        const style = getComputedStyle(ancestor)
        const ancestorRect = ancestor.getBoundingClientRect()
        if (['auto', 'hidden', 'clip', 'scroll'].includes(style.overflowX)) {
          left = Math.max(left, ancestorRect.left)
          right = Math.min(right, ancestorRect.right)
        }
        if (['auto', 'hidden', 'clip', 'scroll'].includes(style.overflowY)) {
          top = Math.max(top, ancestorRect.top)
          bottom = Math.min(bottom, ancestorRect.bottom)
        }
      }
      return right > left && bottom > top ? { left, top, right, bottom } : null
    }
    return candidates.filter(visible).flatMap((element, index) => {
      const rect = clippedRect(element)
      if (rect === null) return []
      // The phone Stage has a Spend strip. Count its shell controls only where a tap can
      // reach them, including while a full-width overlay is open above the Stage.
      if (options.scope === 'shell' && innerWidth <= 480 && element.closest('.rack-stage-strip')) {
        const covered = [rect.left + 1, rect.right - 1].every(x =>
          [rect.top + 1, rect.bottom - 1].every(y =>
            document.elementFromPoint(x, y)?.closest('.rack-overlay-module')))
        if (covered) return []
      }
      const label = (
        element.getAttribute('aria-label') ??
        element.getAttribute('data-testid') ??
        element.textContent ??
        element.tagName
      ).trim().replace(/\s+/gu, ' ').slice(0, 100)
      return [{
        id: `${options.scope}-${index}`,
        label,
        scope: options.scope,
        rect: {
          x: rect.left * options.scaleX + options.offsetX,
          y: rect.top * options.scaleY + options.offsetY,
          width: (rect.right - rect.left) * options.scaleX,
          height: (rect.bottom - rect.top) * options.scaleY,
        },
        interactive: element.matches(interactiveSelector),
        clipped: !(element instanceof SVGElement) && element.clientWidth > 0 &&
          element.scrollWidth > element.clientWidth + 1,
        text_renderer: element instanceof SVGTextElement ? 'svg' : 'dom',
        text_surface: element instanceof SVGTextElement
          ? `${options.scope}:svg-${visualSurfaces.indexOf(element.ownerSVGElement)}`
          : undefined,
      }]
    })
  }, { scope, offsetX, offsetY, scaleX, scaleY, stage })
}

async function collectCanvasTextNodes(targetPage) {
  const nodes = []
  for (const candidateFrame of targetPage.frames()) {
    const offset = candidateFrame === targetPage.mainFrame()
      ? { x: 0, y: 0 }
      : await candidateFrame.frameElement().then((element) => element.boundingBox())
    if (offset === null) continue
    const scope = candidateFrame === targetPage.mainFrame()
      ? 'shell'
      : new URL(candidateFrame.url()).searchParams.get('rack_module') ?? 'unknown-module'
    const frameNodes = await candidateFrame.evaluate((options) => {
      const records = globalThis.__nocturneCanvasTextAudit ?? []
      const seen = new Set()
      const canvases = [...document.querySelectorAll('canvas')]
      return records.flatMap((record, index) => {
        if (!(record.canvas instanceof HTMLCanvasElement) || !record.canvas.isConnected) return []
        const canvasRect = record.canvas.getBoundingClientRect()
        const scaleX = canvasRect.width / record.canvas.width
        const scaleY = canvasRect.height / record.canvas.height
        const key = [record.text, record.x, record.y, record.width, record.height].join(':')
        if (seen.has(key)) return []
        seen.add(key)
        return [{
          id: `${options.scope}-canvas-${index}`,
          label: record.text.slice(0, 100),
          scope: options.scope,
          rect: {
            x: canvasRect.x + record.x * scaleX + options.offsetX,
            y: canvasRect.y + record.y * scaleY + options.offsetY,
            width: record.width * scaleX,
            height: record.height * scaleY,
          },
          interactive: false,
          clipped: false,
          text_renderer: 'canvas',
          text_surface: `${options.scope}:canvas-${canvases.indexOf(record.canvas)}`,
        }]
      })
    }, { scope, offsetX: offset.x, offsetY: offset.y })
    nodes.push(...frameNodes)
  }
  return nodes
}

async function assertDataBearingState(targetPage) {
  const spend = frame(targetPage, 'vitals')
  await spend.getByRole('columnheader', { name: 'Reasoning' }).waitFor()
  await spend.getByRole('rowheader').getByText('Memory curation', { exact: true }).waitFor()
  await targetPage.getByRole('tab', { name: 'Graph' }).click()
  await frame(targetPage, 'memory_graph').locator('.graph-node').first().waitFor()
  const graphNodes = await frame(targetPage, 'memory_graph').locator('.graph-node').count()
  if (graphNodes < 2) throw new Error(`data-bearing graph needs multiple nodes, got ${graphNodes}`)
  await targetPage.getByRole('tab', { name: 'Work' }).click()
  return { spend: 'conversation/model/purpose table', graph_nodes: graphNodes }
}

function installCanvasTextAudit() {
  const records = []
  Object.defineProperty(globalThis, '__nocturneCanvasTextAudit', {
    configurable: false,
    value: records,
  })
  for (const method of ['fillText', 'strokeText']) {
    const original = CanvasRenderingContext2D.prototype[method]
    CanvasRenderingContext2D.prototype[method] = function patchedText(text, x, y, maxWidth) {
      const metrics = this.measureText(String(text))
      const width = Math.min(metrics.width, maxWidth ?? metrics.width)
      const ascent = metrics.actualBoundingBoxAscent || Number.parseFloat(this.font) || 10
      const descent = metrics.actualBoundingBoxDescent || 2
      const left = this.textAlign === 'center'
        ? x - width / 2
        : this.textAlign === 'right' || this.textAlign === 'end'
          ? x - width
          : x
      records.push({
        canvas: this.canvas,
        text: String(text),
        x: left,
        y: y - ascent,
        width,
        height: ascent + descent,
      })
      return original.call(this, text, x, y, maxWidth)
    }
  }
}

function headerFrame(targetPage) {
  return frame(targetPage, 'header')
}

function frame(targetPage, moduleId) {
  return targetPage.frameLocator(`iframe[data-testid="rack-plugin-frame-${moduleId}"]`)
}

function parseBaseUrl(args) {
  const index = args.indexOf('--base-url')
  return index === -1 ? 'http://127.0.0.1:8801' : args[index + 1]
}

function parseWidths(args) {
  const index = args.indexOf('--width')
  if (index === -1) return [...LAYOUT_SWEEP_WIDTHS]
  const width = Number(args[index + 1])
  if (!LAYOUT_SWEEP_WIDTHS.includes(width)) {
    throw new Error(`--width must be one of ${LAYOUT_SWEEP_WIDTHS.join(', ')}`)
  }
  return [width]
}

function parseOutputDir(args) {
  const index = args.indexOf('--evidence-dir')
  return index === -1
    ? dirname(fileURLToPath(import.meta.url))
    : resolve(args[index + 1])
}
