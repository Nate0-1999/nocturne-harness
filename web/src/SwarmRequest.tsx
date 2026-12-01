import { useEffect, useId, useRef, useState } from 'react'
import { Button } from './kit'
import { useRackPlugin } from './rack'
import { failureMessage } from './requestFailure'

export function RequestForm({ jobId, enabled, reload }: { jobId: string; enabled: boolean; reload: () => Promise<void> }) {
  const { events } = useRackPlugin()
  const inputId = useId()
  const [key, setKey] = useState(() => crypto.randomUUID())
  const [text, setText] = useState('')
  const [sending, setSending] = useState(false)
  const [error, setError] = useState('')
  async function submit() {
    setSending(true)
    try {
      await events.dispatch({ type: 'jobs.run', job_id: jobId, request: { key, text } })
      setText(''); setKey(crypto.randomUUID()); setError('')
      await reload()
    } catch (err) { setError(failureMessage(err, 'Request could not be submitted. Try again.')) }
    finally { setSending(false) }
  }
  return <div role="form" aria-label="Workflow request">
    <label htmlFor={inputId}>Request</label>
    <textarea id={inputId} className="kit-field" rows={4} style={{ display: 'block', width: '100%', boxSizing: 'border-box' }} value={text} disabled={sending} onChange={e => setText(e.target.value)} />
    <Button variant="primary" type="button" onClick={() => void submit()} disabled={!enabled || sending || !text.trim()} data-tooltip-detail="Send this input to the saved workflow.">Submit request</Button>
    {error && <p role="alert">{error}</p>}
  </div>
}

const fields = ['request_id', 'user_key', 'target', 'action_id', 'parent_id', 'actor_id', 'kind', 'piece_id', 'attempt_id', 'job_run_id', 'loop_run_id', 'source_ref', 'start_us', 'end_us', 'outcome'] as const
type Mark = Record<typeof fields[number], string | number | null> & { action_id: string; kind: string; start_us: number; end_us: number | null }
export type RequestTrace = { position: number; marks: Mark[]; details: Record<string, { pieces?: string[]; evidence?: string; manager_step?: number }> }
type Proof = { recorded: number; bars: number; differences: number; verified: boolean; mismatches: { problem: string }[] }

function readMarks(chart: HTMLElement) {
  return Array.from(chart.querySelectorAll('.profiler-bar'), bar => Object.fromEntries(fields.map(field => {
    const value = bar.getAttribute(field === 'kind' ? 'data-action-kind' : 'data-' + field)
    return [field, value !== null && (field === 'start_us' || field === 'end_us') ? Number(value) : value]
  })))
}

export function RequestMarks({ thread, trace, now }: { thread: string; trace: RequestTrace; now: number }) {
  const { query, events } = useRackPlugin()
  const chart = useRef<HTMLDivElement>(null)
  const [checked, setChecked] = useState<{ position: number; proof: Proof } | null>(null)
  useEffect(() => {
    const graph = chart.current
    if (!graph) return
    let generation = 0
    async function verify() {
      const version = ++generation
      try {
        const result = await query.query({ resource: 'profile', thread_id: thread, proof: { position: trace.position, marks: readMarks(graph!) } })
        if (version === generation) setChecked({ position: trace.position, proof: result.data as unknown as Proof })
      } catch { if (version === generation) setChecked(null) }
    }
    function invalidate() { setChecked(null); void verify() }
    const observer = new MutationObserver(invalidate)
    observer.observe(graph, { subtree: true, childList: true, attributes: true, attributeFilter: fields.map(field => field === 'kind' ? 'data-action-kind' : 'data-' + field) })
    const unsubscribe = events.subscribe(event => { if (event.direction === 'inbound' && event.envelope.thread_id === thread) invalidate() })
    void verify()
    return () => { ++generation; unsubscribe(); observer.disconnect() }
  }, [query, events, thread, trace.position])
  const root = trace.marks.find(mark => mark.kind === 'request')
  if (!root) return <p>Request journal unavailable.</p>
  const end = root.end_us ?? now * 1e6
  const span = Math.max(1, end - root.start_us)
  const groups = new Map<string, Mark[]>()
  for (const mark of trace.marks) {
    const label = mark.kind === 'worker_attempt' ? 'Worker · ' + mark.piece_id
      : mark.kind === 'model' ? 'Model · ' + (mark.piece_id ?? 'manager')
      : mark.kind === 'check' ? 'Check · ' + mark.piece_id + ' · ' + mark.outcome
      : mark.kind === 'skill' ? 'Skill · ' + mark.outcome : mark.kind
    const lane = groups.get(label) ?? []
    lane.push(mark); groups.set(label, lane)
  }
  const proof = checked?.position === trace.position ? checked.proof : null
  return <><div ref={chart} aria-label="Request actions">
    {Array.from(groups, ([label, marks]) => <div className="profiler-row" key={label}>
      <div className="profiler-name"><strong>{label}</strong></div>
      <div className="profiler-track">{marks.map(mark => {
        const attrs = Object.fromEntries(fields.map(field => [field === 'kind' ? 'data-action-kind' : 'data-' + field, mark[field] ?? undefined]))
        const start = (mark.start_us - root.start_us) / span
        const width = ((mark.end_us ?? end) - mark.start_us) / span
        const detail = trace.details?.[mark.action_id]
        const title = detail?.evidence ?? detail?.pieces?.join(', ') ?? (detail?.manager_step ? 'Manager step ' + detail.manager_step : mark.outcome)
        const color = mark.kind === 'model' || mark.kind === 'skill' ? mark.kind : mark.kind === 'worker_attempt' ? 'tool' : width > 0 ? 'agent' : 'memory'
        return <span key={mark.action_id} className="profiler-bar" {...attrs} data-kind={color}
          style={{ left: start * 100 + '%', width: width * 100 + '%', minWidth: 2 }}
          title={label + ' · ' + (title ?? 'running')} />
      })}</div>
    </div>)}
  </div><p role="status">{proof ? `${proof.recorded} recorded · ${proof.bars} bars · ${proof.differences} differences · ${proof.verified ? 'Verified' : 'Unverified'}` : 'Unverified'}</p>
  {!!proof?.mismatches.length && <ul>{proof.mismatches.map((item, i) => <li key={i}>{item.problem}</li>)}</ul>}</>
}
