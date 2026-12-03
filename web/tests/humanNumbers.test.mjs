import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

import {
  formatHumanCount,
  formatHumanPercent,
  formatHumanQuantity,
  formatHumanScore,
  formatHumanUsd,
  formatLocalTime,
  sumUsd,
} from '../src/humanNumbers.ts'

/** PLAN M2ST3 and SPEC P2.4 require human display precision without changing exact accounting inputs. */
test('formats money, percentages, and quantities for a glanceable instrument', () => {
  assert.equal(formatHumanUsd('1200.000000000000'), '$1,200.00')
  assert.equal(formatHumanUsd('-0.084555772000'), '-$0.08')
  assert.equal(formatHumanUsd('0'), '$0.00')
  assert.equal(formatHumanUsd('0.000084555772'), '<$0.001')
  assert.equal(formatHumanUsd('-0.000000280000'), 'Credit <$0.001')
  assert.equal(formatHumanUsd('0.001'), '$0.001')
  assert.equal(formatHumanUsd('0.004'), '$0.004')
  assert.equal(formatHumanPercent('11.1111111111111111'), '11.1%')
  assert.equal(formatHumanQuantity('12.345678'), '12.3')
  assert.equal(formatHumanCount(12_345), '12.3K')
  assert.equal(formatHumanCount('-12345'), '-12.3K')
  assert.equal(formatHumanCount(0), '0')
  assert.equal(formatLocalTime('2026-11-28T18:00:00Z'), formatLocalTime('2026-11-28T12:00:00-06:00'))
  assert.equal(formatHumanScore('0.0990035746257907776'), '0.099')
  assert.equal(formatHumanScore('-0.0000000028618296346'), '≈0')
})

/** PLAN M8LQ / ADR-024: display boundaries and exact receipt arithmetic apply across instruments. */
test('small amounts, scores and counts keep the same meaning on both sides of zero', () => {
  for (const [value, money, count] of [
    [0, '$0.00', '0'], [1e-9, '<$0.001', '0'], [-1e-9, 'Credit <$0.001', '0'],
    [0.0004, '<$0.001', '0'], [0.00528, '$0.005', '0'], [0.03, '$0.03', '0'],
    [12.5, '$12.50', '12.5'], [1234.5, '$1,234.50', '1.2K'], [1234567, '$1,234,567.00', '1.2M'],
  ]) {
    assert.equal(formatHumanUsd(value), money)
    assert.equal(formatHumanCount(value), count)
  }
  assert.equal(formatHumanQuantity(-1e-9), '0')
  assert.equal(formatHumanPercent(-1e-9), '0.0%')
  assert.equal(formatHumanScore(1e-9), '≈0')
  assert.equal(formatLocalTime('not a date'), '—')
  assert.equal(formatLocalTime(NaN), '—')
  assert.match(formatLocalTime('2026-11-29T03:08:00Z', 'UTC'), /UTC/)
  assert.equal(sumUsd(['0.100', '0.20', '-0.000000280000', null]), '0.299999720000')
})

/** SPEC P2.4 and PLAN M2ST3 keep malformed display inputs loud instead of silently inventing a number. */
test('rejects non-decimal money and non-finite measurements', () => {
  assert.throws(() => formatHumanUsd('1e-8'), /exact decimal string/u)
  assert.throws(() => formatHumanPercent(Number.NaN), /must be finite/u)
})

/** SPEC P2.4 and PLAN M2ST3 make Spend the owner-facing identity of the former Palace Vitals module. */
test('names the owner-facing instrument Spend at the production manifest seam', async () => {
  const rack = await readFile(new URL('../src/rack.tsx', import.meta.url), 'utf8')

  assert.match(rack, /vitals:\s*\{[\s\S]*?name:\s*'Spend'/u)
  assert.match(rack, /palace_state:\s*\{[\s\S]*?name:\s*'Palace State'/u)
})
