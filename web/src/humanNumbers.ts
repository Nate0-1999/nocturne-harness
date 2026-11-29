const DECIMAL = /^-?(?:0|[1-9]\d*)(?:\.\d+)?$/

const moneyToCents = new Intl.NumberFormat(undefined, {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})

const subCentMoney = new Intl.NumberFormat(undefined, {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 3,
  maximumFractionDigits: 3,
})

const percent = new Intl.NumberFormat(undefined, {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
})

const quantity = new Intl.NumberFormat(undefined, {
  maximumFractionDigits: 1,
})

const compactQuantity = new Intl.NumberFormat(undefined, {
  notation: 'compact',
  maximumFractionDigits: 1,
})

const score = new Intl.NumberFormat(undefined, {
  maximumFractionDigits: 3,
})

export const DISPLAY_FLOOR = 0.001

/** ADR-024. Sum the ledger's decimal strings before any conversion to graph coordinates. */
export function sumUsd(values: readonly (string | null)[]): string {
  let total = 0n
  let scale = 0
  for (const value of values) {
    if (value === null) continue
    if (!DECIMAL.test(value)) throw new TypeError('Money must be an exact decimal string')
    const [whole, fraction = ''] = value.split('.')
    if (fraction.length > scale) {
      total *= 10n ** BigInt(fraction.length - scale)
      scale = fraction.length
    }
    total += BigInt(whole + fraction.padEnd(scale, '0'))
  }
  const magnitude = (total < 0n ? -total : total).toString().padStart(scale + 1, '0')
  return (total < 0n ? '-' : '') + (scale ? magnitude.slice(0, -scale) + '.' + magnitude.slice(-scale) : magnitude)
}

/** PLAN M2ST3 HUMAN NUMBERS is presentation-only; source decimals remain untouched. */
export function formatHumanUsd(value: string | number): string {
  const numeric = typeof value === 'number' ? finite(value, 'Money') : decimal(value, 'Money')
  if (numeric !== 0 && Math.abs(numeric) < DISPLAY_FLOOR) {
    const limit = subCentMoney.format(DISPLAY_FLOOR)
    return numeric < 0 ? `Credit <${limit}` : `<${limit}`
  }
  return Math.abs(numeric) > 0 && Math.abs(numeric) < 0.01
    ? subCentMoney.format(numeric)
    : moneyToCents.format(numeric || 0)
}

/** PLAN M2ST3 renders percentages at one decimal without changing their ledger value. */
export function formatHumanPercent(value: string | number): string {
  return `${percent.format(atTenths(value, 'Percentage'))}%`
}

/** PLAN M2ST3 keeps measured rates readable while preserving raw values upstream. */
export function formatHumanQuantity(value: string | number): string {
  return quantity.format(atTenths(value, 'Quantity'))
}

/** SPEC P2.2 keeps token scale glanceable in Context Bars. */
export function formatHumanCount(value: string | number): string {
  return compactQuantity.format(atTenths(value, 'Count'))
}

function atTenths(value: string | number, name: string): number {
  const numeric = finite(value, name)
  return Math.abs(numeric) < 0.05 ? 0 : numeric
}

const timeOptions = { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' } as const
const localTime = new Intl.DateTimeFormat(undefined, timeOptions)
const utcTime = new Intl.DateTimeFormat(undefined, { ...timeOptions, timeZone: 'UTC', timeZoneName: 'short' })
export function formatLocalTime(value: string | number, zone?: 'UTC'): string {
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? (zone ? utcTime : localTime).format(date) : '—'
}

/** F044 keeps ordinary score readouts compact while exact decimals stay upstream. */
export function formatHumanScore(value: string | number): string {
  const numeric = finite(value, 'Score')
  if (numeric === 0) return '0'
  if (Math.abs(numeric) < DISPLAY_FLOOR) return '≈0'
  return score.format(numeric)
}

function decimal(value: string, name: string): number {
  if (!DECIMAL.test(value)) {
    throw new TypeError(`${name} must be an exact decimal string`)
  }
  return finite(value, name)
}

function finite(value: string | number, name: string): number {
  const numeric = typeof value === 'number' ? value : Number(value)
  if (!Number.isFinite(numeric)) {
    throw new TypeError(`${name} must be finite`)
  }
  return numeric
}
