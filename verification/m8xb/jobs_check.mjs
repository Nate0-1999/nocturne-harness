/** A-069: the owner can identify the failed check beside a healthy workflow. */
import { createRequire } from 'node:module'

const { chromium } = createRequire(new URL('../../web/package.json', import.meta.url))('playwright-core')
const argument = name => process.argv[process.argv.indexOf(name) + 1]
const browser = await chromium.launch({ channel: 'chrome', headless: true })
try {
  const page = await browser.newPage()
  const reason = 'Cannot read the trigger. Check the watched path and permissions.'
  await page.route('**/v1/jobs', route => route.fulfill({ json: {
    jobs: [
      { job_id: 'invoice', definition: { name: 'Invoice inbox' }, enabled: true, check_error: reason },
      { job_id: 'calendar', definition: { name: 'Calendar' }, enabled: true },
    ],
    runs: [],
  } }))
  await page.goto(`${argument('--base-url')}/?fixture=${encodeURIComponent(argument('--fixture'))}`)
  const sheet = page.getByRole('button', { name: 'Sheet', exact: true })
  if (await sheet.getAttribute('aria-pressed') !== 'true') await sheet.click()
  const selector = '[data-testid="rack-plugin-frame-jobs"]'
  if (!await page.locator(selector).count()) {
    const library = page.getByRole('button', { name: 'Library', exact: true })
    await library.click()
    await page.getByRole('button', { name: 'Add Jobs', exact: true }).click()
    await library.click()
  }
  const jobs = page.frameLocator(selector)
  const failed = jobs.getByRole('row', { name: /Invoice inbox/i })
  await failed.getByRole('cell', { name: 'Check failed', exact: true }).waitFor()
  await failed.getByRole('cell', { name: reason, exact: true }).waitFor()
  await jobs.getByRole('row', { name: /Calendar/i }).getByRole('cell', { name: 'Ready', exact: true }).waitFor()
  console.log('Jobs showed the failed check and reason on Invoice inbox, and Ready on Calendar.')
} finally {
  await browser.close()
}
