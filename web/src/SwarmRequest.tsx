import { useEffect, useId, useRef, useState } from 'react'
import { Button, Chip } from './kit'
import { useRackPlugin } from './rack'
import { failureMessage } from './requestFailure'

export function RequestForm({ jobId, enabled, reload }: { jobId: string; enabled: boolean; reload: () => Promise<void> }) {
  const { events } = useRackPlugin()
  const inputId = useId()
  const [key, setKey] = useState(() => crypto.randomUUID())
  const [text, setText] = useState('')
  const [sending, setSending] = useState(false)
  const [error, setError] = useState('')
  const submitted = useRef<string | null>(null)
  async function submit() {
    setSending(true)
    submitted.current = text
    try {
      await events.dispatch({ type: 'jobs.run', job_id: jobId, request: { key, text } })
      setText(''); setKey(crypto.randomUUID()); setError('')
      submitted.current = null
      await reload()
    } catch (err) { setError(failureMessage(err, 'Request could not be submitted. Try again.')) }
    finally { setSending(false) }
  }
  return <div role="form" aria-label="Workflow request">
    <label htmlFor={inputId}>Request</label>
    <textarea id={inputId} className="kit-field" rows={4} style={{ display: 'block', width: '100%', boxSizing: 'border-box' }} value={text} disabled={sending} onChange={e => {
      if (submitted.current !== null && submitted.current !== e.target.value) {
        setKey(crypto.randomUUID()); submitted.current = null; setError('')
      }
      setText(e.target.value)
    }} />
    <Button variant="primary" type="button" onClick={() => void submit()} disabled={!enabled || sending || !text.trim()} data-tooltip-detail="Send this input to the saved workflow.">Submit request</Button>
    {error && <p role="alert">{error}</p>}
  </div>
}

const fields = ['request_id', 'user_key', 'target', 'action_id', 'parent_id', 'actor_id', 'kind', 'piece_id', 'attempt_id', 'job_run_id', 'loop_run_id', 'source_ref', 'start_us', 'end_us', 'outcome'] as const
type Mark = Record<typeof fields[number], string | number | null> & { action_id: string; kind: string; start_us: number; end_us: number | null }
export type RequestTrace = { position: number; standalone: boolean; incomplete_state?: 'interrupted' | 'completed' | 'cancelled' | 'failed'; marks: Mark[]; details: Record<string, { pieces?: string[]; evidence?: string; manager_step?: number }> }
const requestKinds: Record<string, string> = {
  request: 'Request', manager: 'Manager', model: 'Model call', skill: 'Skill', cut: 'Plan',
  worker_attempt: 'Worker', check: 'Check', assembly: 'Assembly', spend_wall: 'Spend wall',
}
export function RequestLegend({ trace }: { trace: RequestTrace }) {
  return Array.from(new Set(trace.marks.map(mark => mark.kind)), kind =>
    <Chip key={kind} className="profiler-key" data-kind={kind}>{requestKinds[kind] ?? kind}</Chip>)
}
type Proof = { recorded: number; bars: number; differences: number; verified: boolean; mismatches: { problem: string }[] }

function readMarks(chart: HTMLElement) {
  const root = chart.querySelector<HTMLElement>('[data-action-kind=request]')
  const start = Number(root?.dataset.start_us)
  const end = Number(root?.dataset.end_us)
  function matchesLayout(bar: HTMLElement) {
    const box = bar.getBoundingClientRect()
    const track = bar.parentElement!
    if (!bar.checkVisibility({ opacityProperty: true, visibilityProperty: true }) || !box.width || !box.height) return false
    if (!Number.isFinite(end) || end <= start) return true
    const scale = track.clientWidth / (end - start)
    const left = Math.min((Number(bar.dataset.start_us) - start) * scale, track.clientWidth - 5)
    const width = Math.max(5, (Number(bar.dataset.end_us) - Number(bar.dataset.start_us)) * scale)
    const bounds = track.getBoundingClientRect()
    const zoom = bounds.width / track.offsetWidth
    return bar.offsetParent === track && Math.abs((box.left - bounds.left) / zoom - track.clientLeft - left) <= 1
      && Math.abs(box.width / zoom - width) <= 1
  }
  return Array.from(chart.querySelectorAll<HTMLElement>('.profiler-bar'), bar => {
    const placed = matchesLayout(bar)
    return Object.fromEntries(fields.map(field => {
      // An invisible or misplaced bar cannot attest a start time on this axis.
      if (field === 'start_us' && !placed) return [field, null]
      const value = bar.getAttribute(field === 'kind' ? 'data-action-kind' : 'data-' + field)
      return [field, value !== null && (field === 'start_us' || field === 'end_us') ? Number(value) : value]
    }))
  })
}

export function RequestMarks({ thread, trace, now }: { thread: string; trace: RequestTrace; now: number }) {
  const { query, events } = useRackPlugin()
  const chart = useRef<HTMLDivElement>(null)
  const [checked, setChecked] = useState<{ position: number; proof: Proof | null } | null>(null)
  useEffect(() => {
    const graph = chart.current
    if (!graph || trace.incomplete_state) return
    let generation = 0
    let retry: ReturnType<typeof setTimeout>
    async function verify() {
      clearTimeout(retry)
      const version = ++generation
      try {
        const result = await query.query({ resource: 'profile', thread_id: thread, proof: { position: trace.position, marks: readMarks(graph!) } })
        if (version === generation) setChecked({ position: trace.position, proof: result.data as unknown as Proof })
      } catch {
        if (version === generation) setChecked({ position: trace.position, proof: null })
      } finally {
        if (version === generation) retry = setTimeout(() => void verify(), 5000)
      }
    }
    function invalidate() { setChecked(null); void verify() }
    const observer = new MutationObserver(invalidate)
    observer.observe(graph, { subtree: true, childList: true, attributes: true })
    const resized = new ResizeObserver(invalidate)
    resized.observe(graph)
    const unsubscribe = events.subscribe(event => { if (event.direction === 'inbound' && event.envelope.thread_id === thread) invalidate() })
    void verify()
    return () => { ++generation; clearTimeout(retry); unsubscribe(); observer.disconnect(); resized.disconnect() }
  }, [query, events, thread, trace.position, trace.incomplete_state])
  const root = trace.marks.find(mark => mark.kind === 'request')
  if (!root) return <p>Request journal unavailable.</p>
  const end = root.end_us ?? now * 1e6
  const span = Math.max(1, end - root.start_us)
  const groups = new Map<string, Mark[]>()
  for (const mark of trace.marks) {
    const label = mark.kind === 'worker_attempt' ? 'Worker · ' + mark.piece_id
      : mark.kind === 'model' ? 'Model · ' + (mark.piece_id ?? 'manager')
      : mark.kind === 'check' ? 'Check · ' + mark.piece_id + ' · ' + mark.outcome
      : mark.kind === 'skill' ? 'Skill · ' + mark.outcome : requestKinds[mark.kind] ?? mark.kind
    const lane = groups.get(label) ?? []
    lane.push(mark); groups.set(label, lane)
  }
  const proof = !trace.incomplete_state && checked?.position === trace.position ? checked.proof : null
  const unavailable = checked?.position === trace.position && checked.proof === null
  const incomplete = root.end_us === null && proof?.mismatches.some(item => item.problem === 'open action on settled request')
  return <><div ref={chart} aria-label="Request actions">
    {Array.from(groups, ([label, marks]) => marks.map((mark, index) => {
        const attrs = Object.fromEntries(fields.map(field => [field === 'kind' ? 'data-action-kind' : 'data-' + field, mark[field] ?? undefined]))
        const start = (mark.start_us - root.start_us) / span
        const width = ((mark.end_us ?? end) - mark.start_us) / span
        const detail = trace.details?.[mark.action_id]
        const title = detail?.evidence ?? detail?.pieces?.join(', ') ?? (detail?.manager_step ? 'Manager step ' + detail.manager_step : mark.outcome)
        return <div className="profiler-row" key={mark.action_id}>
          <div className="profiler-name"><strong>{label}{marks.length > 1 && ' · ' + (index + 1)}</strong></div>
          <div className="profiler-track"><span className="profiler-bar" {...attrs} data-kind={mark.kind}
            style={{ left: `min(${start * 100}%, calc(100% - 5px))`, width: width * 100 + '%', minWidth: 5, padding: 0 }}
            title={label + ' · ' + (title ?? (trace.incomplete_state ? 'end unrecorded' : 'running'))} /></div>
        </div>
    }))}
  </div><p role="status">{trace.incomplete_state
    ? (trace.incomplete_state === 'interrupted' ? 'Request interrupted. Its trace is incomplete.' : 'Request ended. Its trace was interrupted and is incomplete.')
    : incomplete ? 'Trace unavailable.' : proof ? `${proof.recorded} recorded · ${proof.bars} bars · ${proof.differences} differences · ${proof.verified ? 'Verified' : 'Unverified'}` : unavailable ? 'Proof unavailable.' : 'Unverified'}</p>
  {!!proof?.mismatches.length && <ul>{proof.mismatches.map((item, i) => <li key={i}>{item.problem}</li>)}</ul>}</>
}
