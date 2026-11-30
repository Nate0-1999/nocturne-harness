/** ADR-012: exercise the owner's editable draft and the signed request from the T3 module. */
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'
import { test, before, after } from 'node:test'

const { chromium } = createRequire(new URL('../../web/package.json', import.meta.url))('playwright-core')
const arg = (name) => process.argv[process.argv.indexOf(name) + 1]
const output = arg('--evidence-dir')
const base = arg('--base-url')
const draft = {
  event_kind: 'symphony_deliberation', draft_id: '01M8SEAAAAAAAAAAAAAAAAAAAA',
  objective: 'Compare the marker implementations', motivation: 'Check two independent attempts.',
  recipe: [{ step_id: 'marker', title: 'Create the marker', done_when: 'File bytes match.', search: true }],
  judge_charters: ['motivation', 'implementation', 'performance'].map(seat => ({
    seat, rubric: ['Check the marker'], evidence_requirements: ['File diff'],
    metrics: seat === 'performance' ? ['Byte count'] : [],
  })),
  authority: { attempts: 2, max_rounds: 1, depth_cap: 0, children_per_attempt: 0,
    duration_minutes: 5, spend_wall_usd: '0.24', signed: false },
}
let browser
before(async () => {
  await mkdir(output, { recursive: true })
  browser = await chromium.launch({ channel: 'chrome', headless: true })
})
after(async () => { await browser?.close() })

async function openCard(t, surface) {
  const page = await browser.newPage({ viewport: { width: 1267, height: 928 } })
  t.after(() => page.close())
  const submissions = []
  const submitted = Promise.withResolvers()
  await page.route('**/v1/t3/front/frame*', route => route.fulfill({ json:
    route.request().method() === 'POST' ? { url: '/__scenario__/identity' } : { running: true } }))
  await page.routeWebSocket('**/ws', socket => {
    const server = socket.connectToServer()
    socket.onMessage(raw => {
      const event = JSON.parse(raw)
      if (event.type === 'prompt.submit') {
        submissions.push(event.payload)
        submitted.resolve(event.payload.symphony)
      }
      else server.send(raw)
    })
    server.onMessage(raw => {
      const event = JSON.parse(raw)
      if (event.type === 'thread.snapshot') {
        event.payload.messages.push({ role: 'assistant', message_id: draft.draft_id, run_id: draft.draft_id,
          content: '', thinking: '', partial: false, events: [draft] })
      }
      socket.send(JSON.stringify(event))
    })
  })
  await page.goto(base)
  let place = page.getByTestId('t3-module-crossing')
  if (surface === 'conversation') {
    await page.getByRole('navigation', { name: 'Off-screen modules' }).getByRole('button', { name: 'Conversation', exact: true }).click()
    place = page.frameLocator('iframe[data-testid="rack-plugin-frame-conversation"]')
  }
  const card = place.getByTestId('symphony-deliberation').last()
  await card.waitFor()
  return { card, page, submissions, submitted: submitted.promise, sign: card.getByRole('button', { name: 'Sign & run Symphony' }) }
}

test('a judge can use blank lines without adding empty signed criteria', { timeout: 25000 }, async t => {
  const { card, sign, submitted } = await openCard(t, 'conversation')
  const rubric = card.getByLabel('Rubric').first()
  await rubric.fill('Read the diff\n\nCheck the bytes\n')
  await card.getByRole('checkbox', { name: /I authorize/ }).check()
  assert.equal(await sign.isEnabled(), true)
  await sign.click()
  assert.deepEqual((await submitted).judge_charters[0].rubric, ['Read the diff', 'Check the bytes'])
})

test('missing limits and empty judge fields name the field that needs attention', async t => {
  const { page, card, sign } = await openCard(t, 'conversation')
  const attempts = card.getByLabel('Attempts', { exact: true })
  await attempts.fill('')
  assert.equal(await sign.isEnabled(), false)
  await card.getByText('Launch limits are not set.').waitFor()
  await card.getByText('Set Attempts to a whole number of 1 or more.').waitFor()
  await sign.scrollIntoViewIfNeeded()
  await page.screenshot({ path: join(output, 'limits-1267.png') })
  await attempts.fill('2')
  await card.getByLabel('Required evidence').nth(1).fill(' \n')
  await card.getByText('Enter required evidence for the implementation judge.').waitFor()
  assert.equal(await sign.isEnabled(), false)
  await sign.scrollIntoViewIfNeeded()
  await page.mouse.move(0, 0)
  await page.screenshot({ path: join(output, 'missing-evidence-1267.png') })
})

test('the T3 module shows which draft is signed and sends its own edited plan', async t => {
  const { page, card, sign, submissions } = await openCard(t, 't3')
  await card.getByText('Each draft can be signed separately.', { exact: false }).waitFor()
  const objective = card.getByLabel('Desired outcome')
  await objective.fill('Review the marker from T3')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('button', { name: 'Fit T3 to the window' }).click()
  await objective.scrollIntoViewIfNeeded()
  await page.screenshot({ path: join(output, 't3-draft-390.png') })
  assert.equal(await sign.isEnabled(), false)
  await card.getByRole('checkbox', { name: /I authorize/ }).check()
  await sign.click()
  await card.getByText('Signed and launched.', { exact: false }).waitFor()
  assert.equal(submissions.length, 1)
  assert.equal(submissions[0].symphony.draft_id, draft.draft_id)
  assert.equal(submissions[0].symphony.objective, 'Review the marker from T3')
  assert.equal(submissions[0].symphony.authority.signed, true)
})
