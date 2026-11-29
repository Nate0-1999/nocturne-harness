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
  maximumSignificantDigits: 3,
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

/** PLAN M2ST3 HUMAN NUMBERS is presentation-only; source decimals remain untouched. */
export function formatHumanUsd(value: string | number): string {
  const numeric = typeof value === 'number' ? finite(value, 'Money') : decimal(value, 'Money')
  if (numeric !== 0 && Math.abs(numeric) < 0.001) return numeric < 0 ? '>-$0.001' : '<$0.001'
  return Math.abs(numeric) > 0 && Math.abs(numeric) < 0.01
    ? subCentMoney.format(numeric)
    : moneyToCents.format(numeric)
}

/** PLAN M2ST3 renders percentages at one decimal without changing their ledger value. */
export function formatHumanPercent(value: string | number): string {
  return `${percent.format(finite(value, 'Percentage'))}%`
}

/** PLAN M2ST3 keeps measured rates readable while preserving raw values upstream. */
export function formatHumanQuantity(value: string | number): string {
  return quantity.format(finite(value, 'Quantity'))
}

/** SPEC P2.2 keeps token scale glanceable in Context Bars. */
export function formatHumanCount(value: string | number): string {
  return compactQuantity.format(finite(value, 'Count'))
}

const localTime = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
export function formatLocalTime(value: string): string {
  return localTime.format(new Date(value))
}

/** F044 keeps ordinary score readouts compact while exact decimals stay upstream. */
export function formatHumanScore(value: string | number): string {
  const numeric = finite(value, 'Score')
  if (numeric === 0) return '0'
  if (Math.abs(numeric) < 0.001) return numeric.toExponential(2)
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
