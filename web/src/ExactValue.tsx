import { useId, useRef, type ReactNode } from 'react'
import { formatHumanCount, formatHumanPercent, formatHumanScore, formatHumanUsd, formatLocalTime } from './humanNumbers'

/** The ledger's source string stays selectable, even inside a scrolling module frame. */
export function ExactValue({ raw, children }: { raw: string | number | (() => string); children: ReactNode }) {
  const id = useId()
  const tip = useRef<HTMLSpanElement>(null)
  function show(anchor: HTMLElement) {
    const node = tip.current
    if (!node || node.matches(':popover-open')) return
    node.textContent = String(typeof raw === 'function' ? raw() : raw)
    node.showPopover()
    const rect = anchor.getBoundingClientRect()
    node.style.left = `${Math.max(0, Math.min(rect.left, innerWidth - node.offsetWidth))}px`
    node.style.top = `${Math.max(0, rect.bottom + node.offsetHeight <= innerHeight ? rect.bottom - 1 : rect.top - node.offsetHeight + 1)}px`
  }
  return <span className="exact-value" tabIndex={0} aria-describedby={id}
    onPointerEnter={event => show(event.currentTarget)} onFocus={event => show(event.currentTarget)}
    onPointerLeave={event => { if (!event.currentTarget.matches(':focus-within')) tip.current?.hidePopover() }}
    onBlur={() => tip.current?.hidePopover()} onKeyDown={event => { if (event.key === 'Escape') tip.current?.hidePopover() }}>
    {children}<span ref={tip} id={id} popover="manual" role="tooltip" className="exact-value__tip"
      onClick={event => event.stopPropagation()} />
  </span>
}

export function Money({ value }: { value: string | number }) {
  return <ExactValue raw={value}>{formatHumanUsd(value)}</ExactValue>
}

export function Count({ value }: { value: string | number }) {
  return <ExactValue raw={value}>{formatHumanCount(value)}</ExactValue>
}

export function Score({ value }: { value: string | number }) {
  return <ExactValue raw={value}>{formatHumanScore(value)}</ExactValue>
}

export function Percent({ value }: { value: string | number }) {
  return <ExactValue raw={value}>{formatHumanPercent(value)}</ExactValue>
}

export function LocalTime({ value, zone, raw = value }: { value: string | number; zone?: 'UTC'; raw?: string | number }) {
  return <ExactValue raw={raw}><time dateTime={typeof value === 'string' ? value : undefined}>{formatLocalTime(value, zone)}</time></ExactValue>
}
