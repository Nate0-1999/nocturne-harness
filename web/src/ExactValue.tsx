import { useId, useRef, type ReactNode } from 'react'
import { formatHumanCount, formatHumanUsd, formatLocalTime } from './humanNumbers'

/** The ledger's source string stays selectable, even inside a scrolling module frame. */
export function ExactValue({ raw, children }: { raw: string | number; children: ReactNode }) {
  const id = useId()
  const tip = useRef<HTMLSpanElement>(null)
  function show(anchor: HTMLElement) {
    const node = tip.current
    if (!node) return
    node.showPopover()
    const rect = anchor.getBoundingClientRect()
    node.style.left = `${Math.max(0, Math.min(rect.left, innerWidth - node.offsetWidth))}px`
    node.style.top = `${Math.max(0, rect.bottom + node.offsetHeight <= innerHeight ? rect.bottom - 1 : rect.top - node.offsetHeight + 1)}px`
  }
  return <span className="exact-value" tabIndex={0} aria-describedby={id}
    onPointerEnter={event => show(event.currentTarget)} onFocus={event => show(event.currentTarget)}
    onPointerLeave={event => { if (!event.currentTarget.matches(':focus-within')) tip.current?.hidePopover() }}
    onBlur={() => tip.current?.hidePopover()} onKeyDown={event => { if (event.key === 'Escape') tip.current?.hidePopover() }}>
    {children}<span ref={tip} id={id} popover="manual" role="tooltip" className="exact-value__tip">{raw}</span>
  </span>
}

export function Money({ value }: { value: string | number }) {
  return <ExactValue raw={value}>{formatHumanUsd(value)}</ExactValue>
}

export function Count({ value }: { value: string | number }) {
  return <ExactValue raw={value}>{formatHumanCount(value)}</ExactValue>
}

export function LocalTime({ value }: { value: string }) {
  return <ExactValue raw={value}><time dateTime={value}>{formatLocalTime(value)}</time></ExactValue>
}
