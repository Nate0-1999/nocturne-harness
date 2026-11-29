/** PLAN M8LQ / ADR-024. Real pointer selection must survive sampling and keep ledger inputs exact. */
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright-core'
import { build } from 'vite'

const fixture = fileURLToPath(new URL('../../verification/m2st3/exact_values.fixture.tsx', import.meta.url))
const bundles = await build({
  configFile: false,
  define: { 'process.env.NODE_ENV': '"production"' },
  logLevel: 'error',
  resolve: { dedupe: ['react', 'react-dom'] },
  build: { write: false, lib: { entry: fixture, name: 'ExactValueFixture', formats: ['iife'] } },
  oxc: { jsx: { runtime: 'automatic' } },
})
const { output } = Array.isArray(bundles) ? bundles[0] : bundles
const browser = await chromium.launch({ channel: 'chrome' })
try {
  const page = await browser.newPage()
  page.setDefaultTimeout(5000)
  page.on('pageerror', error => { throw error })
  await page.route('http://127.0.0.1/fixture', route => route.fulfill({ contentType: 'text/html', body: '<main></main>' }))
  await page.goto('http://127.0.0.1/fixture')
  await page.addStyleTag({ content: output.find(asset => asset.type === 'asset' && asset.fileName.endsWith('.css')).source })
  await page.addScriptTag({ content: output[0].code })
  async function inspect(label, raw) {
    const anchor = page.locator('.exact-value').filter({ hasText: label }).first()
    await anchor.hover()
    const tip = anchor.getByRole('tooltip')
    assert.equal(await tip.innerText(), raw)
    return tip
  }
  await inspect('$0.005', '0.005280000000')
  await inspect('1.2M', '1234567')
  await inspect('≈0', '-0.0000000222')
  const bar = page.locator('.contribution-row').filter({ hasText: 'bias' }).locator('b')
  assert.ok(await bar.evaluate(el => parseFloat(el.style.width) < 1))
  const time = await inspect('—', 'invalid')
  await time.click()
  assert.equal(await page.title(), '')
  const frames = await inspect('Frames', '30')
  await frames.evaluate(el => {
    const range = document.createRange()
    range.selectNodeContents(el)
    getSelection().removeAllRanges()
    getSelection().addRange(range)
  })
  await page.getByText('Next sample').evaluate(el => el.click())
  assert.equal(await page.evaluate(() => getSelection().toString()), '30')
  await page.getByText('Next sample').hover()
  await inspect('Frames', '31')
} finally {
  await browser.close()
}
