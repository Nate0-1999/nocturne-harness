import { useMemo, useState } from 'react'

/* eslint-disable react-refresh/only-export-components -- pure event parsers are exported beside their owning cards for protocol tests */

import type {
  JsonObject,
  SymphonyAuthority,
  SymphonyJudgeCharter,
  SymphonyLaunch,
  SymphonyRecipeStep,
} from './protocol'
import { useRackPlugin } from './rack'
import { Button, TextArea, TextField, Toggle } from './kit'
import { formatHumanUsd } from './humanNumbers'
import type { DeckStack } from './SymphonyDeck'

type DraftAuthority = { [K in keyof Omit<SymphonyAuthority, 'signed'>]: SymphonyAuthority[K] | '' } & { signed: boolean }

function limitIssue(authority: DraftAuthority): string | null {
  for (const [label, value, minimum] of [
    ['Attempts', authority.attempts, 1], ['Rounds', authority.max_rounds, 1],
    ['Depth', authority.depth_cap, 0], ['Children / attempt', authority.children_per_attempt, 0],
    ['Minutes', authority.duration_minutes, 1],
  ] as const) {
    if (typeof value !== 'number' || !Number.isInteger(value) || value < minimum)
      return `Set ${label} to a whole number of ${minimum} or more.`
  }
  const spend = Number(authority.spend_wall_usd)
  return Number.isFinite(spend) && spend > 0 ? null : 'Set Spend USD to an amount greater than zero.'
}

function filledLines(items: string[]): string[] {
  return items.map((item) => item.trim()).filter(Boolean)
}

function planIssue(objective: string, motivation: string, recipe: SymphonyRecipeStep[], charters: SymphonyJudgeCharter[]): string | null {
  if (!objective.trim()) return 'Enter the desired outcome.'
  if (!motivation.trim()) return 'Say why this needs a Symphony.'
  for (const [index, step] of recipe.entries()) {
    if (!step.title.trim()) return `Give step ${index + 1} a title.`
    if (!step.done_when.trim()) return `Fill in Done when for step ${index + 1}.`
  }
  for (const charter of charters) {
    if (!charter.rubric.length) return `Enter a rubric for the ${charter.seat} judge.`
    if (!charter.evidence_requirements.length) return `Enter required evidence for the ${charter.seat} judge.`
    if (charter.seat === 'performance' && !charter.metrics.length) return 'Enter the performance judge’s precalculated metric.'
  }
  return null
}

function counted(count: number | '', one: string, many = `${one}s`): string {
  return `${count === '' ? '—' : count} ${count === 1 ? one : many}`
}

interface SymphonyDraft {
  draft_id: string
  objective: string
  motivation: string
  recipe: SymphonyRecipeStep[]
  judge_charters: SymphonyJudgeCharter[]
  authority: DraftAuthority
}

interface SymphonyResult {
  symphony_id: string
  state: 'completed'
  execution_kind: 'supervised'
  result: string
  search_step_ids: string[]
  timeline: string[]
  launch: SymphonyLaunch
}

function record(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null
}

function text(value: unknown): string | null {
  return typeof value === 'string' ? value : null
}

function integer(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) ? value : null
}

function strings(value: unknown): string[] | null {
  return Array.isArray(value) && value.every((item) => typeof item === 'string')
    ? value
    : null
}

function parseStep(value: unknown): SymphonyRecipeStep | null {
  const item = record(value)
  if (item === null) return null
  const stepId = text(item.step_id)
  const title = text(item.title)
  const doneWhen = text(item.done_when)
  if (stepId === null || title === null || doneWhen === null || typeof item.search !== 'boolean') {
    return null
  }
  return { step_id: stepId, title, done_when: doneWhen, search: item.search,
    ...(Array.isArray(item.stratagems) ? { stratagems: strings(item.stratagems) ?? [] } : {}) }
}

function parseCharter(value: unknown): SymphonyJudgeCharter | null {
  const item = record(value)
  if (
    item === null ||
    (item.seat !== 'motivation' && item.seat !== 'implementation' && item.seat !== 'performance')
  ) return null
  const rubric = strings(item.rubric)
  const evidence = strings(item.evidence_requirements)
  const metrics = strings(item.metrics)
  if (rubric === null || evidence === null || metrics === null) return null
  return {
    seat: item.seat,
    rubric,
    evidence_requirements: evidence,
    metrics,
  }
}

function parseAuthority(value: unknown): DraftAuthority | null {
  const item = record(value)
  if (item === null) return null
  const attempts = item.attempts === null ? '' : integer(item.attempts)
  const maxRounds = item.max_rounds === null ? '' : integer(item.max_rounds)
  const depthCap = item.depth_cap === null ? '' : integer(item.depth_cap)
  const children = item.children_per_attempt === null ? '' : integer(item.children_per_attempt)
  const minutes = item.duration_minutes === null ? '' : integer(item.duration_minutes)
  const spend = item.spend_wall_usd === null ? '' : text(item.spend_wall_usd)
  if (
    attempts === null || maxRounds === null || depthCap === null || children === null ||
    minutes === null || spend === null || typeof item.signed !== 'boolean'
  ) return null
  return {
    attempts,
    spend_wall_usd: spend,
    max_rounds: maxRounds,
    depth_cap: depthCap,
    children_per_attempt: children,
    duration_minutes: minutes,
    signed: item.signed,
  }
}

export function parseSymphonyDraft(value: JsonObject): SymphonyDraft | null {
  if (value.event_kind !== 'symphony_deliberation') return null
  const draftId = text(value.draft_id)
  const objective = text(value.objective)
  const motivation = text(value.motivation)
  const recipe = Array.isArray(value.recipe) ? value.recipe.map(parseStep) : []
  const charters = Array.isArray(value.judge_charters)
    ? value.judge_charters.map(parseCharter)
    : []
  const authority = parseAuthority(value.authority)
  if (
    draftId === null || objective === null || motivation === null || authority === null ||
    recipe.length === 0 || recipe.some((step) => step === null) ||
    charters.length !== 3 || charters.some((charter) => charter === null)
  ) return null
  return {
    draft_id: draftId,
    objective,
    motivation,
    recipe: recipe as SymphonyRecipeStep[],
    judge_charters: charters as SymphonyJudgeCharter[],
    authority,
  }
}

export function parseSymphonyResult(value: JsonObject): SymphonyResult | null {
  if (value.event_kind !== 'symphony_result') return null
  const symphonyId = text(value.symphony_id)
  const result = text(value.result)
  const searchSteps = strings(value.search_step_ids)
  const timeline = strings(value.timeline)
  const launch = record(value.launch)
  if (
    symphonyId === null || result === null || searchSteps === null || timeline === null ||
    value.state !== 'completed' || value.execution_kind !== 'supervised' || launch === null
  ) return null
  return {
    symphony_id: symphonyId,
    result,
    search_step_ids: searchSteps,
    timeline,
    state: 'completed',
    execution_kind: 'supervised',
    launch: launch as SymphonyLaunch,
  }
}

function replaceAt<T>(items: T[], index: number, value: T): T[] {
  return items.map((item, candidate) => candidate === index ? value : item)
}

export function SymphonyDeliberationCard({ event, launched }: { event: JsonObject; launched?: DeckStack }) {
  const draft = useMemo(() => parseSymphonyDraft(event), [event])
  const { events } = useRackPlugin()
  // M3SF / M3EX-11: a launched draft re-renders what was signed, not the blank defaults.
  const signedLaunch = launched?.launch
  const [objective, setObjective] = useState(signedLaunch?.objective ?? draft?.objective ?? '')
  const [motivation, setMotivation] = useState(signedLaunch?.motivation ?? draft?.motivation ?? '')
  const [recipe, setRecipe] = useState(signedLaunch?.recipe ?? draft?.recipe ?? [])
  const [charters, setCharters] = useState(signedLaunch?.judge_charters ?? draft?.judge_charters ?? [])
  const [authority, setAuthority] = useState<DraftAuthority | null>(
    signedLaunch === undefined ? draft?.authority ?? null : { ...signedLaunch.authority, signed: false },
  )
  const [status, setStatus] = useState('Sign the deliberation to launch.')
  // Launching lasts until a newer stack for this draft arrives; a block reopens signing.
  const [sentFrom, setSentFrom] = useState<string | null | undefined>(undefined)
  const busy = sentFrom !== undefined && sentFrom === (launched?.symphony_id ?? null)
  const locked = launched !== undefined && launched.state !== 'blocked'

  if (draft === null || authority === null) return null
  const draftId = draft.draft_id
  const currentAuthority = authority
  const signedCharters = charters.map((charter) => ({
    ...charter, rubric: filledLines(charter.rubric),
    evidence_requirements: filledLines(charter.evidence_requirements), metrics: filledLines(charter.metrics),
  }))
  const invalidLimit = limitIssue(authority)
  const waitingFor = planIssue(objective, motivation, recipe, signedCharters) ?? invalidLimit ??
    (authority.signed ? null : 'Authorize the limits before signing.')
  const complete = waitingFor === null

  function updateStep(index: number, update: Partial<SymphonyRecipeStep>) {
    setRecipe((current) => replaceAt(current, index, { ...current[index]!, ...update }))
  }

  function updateCharter(index: number, field: 'rubric' | 'evidence_requirements' | 'metrics', value: string) {
    setCharters((current) => replaceAt(current, index, {
      ...current[index]!,
      [field]: value.split('\n'),
    }))
  }

  async function launch() {
    if (!complete || busy || locked) return
    setSentFrom(launched?.symphony_id ?? null)
    setStatus('Launching the separately identified proof stack…')
    const signed: SymphonyLaunch = {
      draft_id: draftId,
      objective: objective.trim(),
      motivation: motivation.trim(),
      recipe: recipe.map((step) => ({
        ...step,
        title: step.title.trim(),
        done_when: step.done_when.trim(),
        stratagems: (step.stratagems ?? []).map((item) => item.trim()).filter(Boolean),
      })),
      judge_charters: signedCharters,
      authority: {
        attempts: Number(currentAuthority.attempts), max_rounds: Number(currentAuthority.max_rounds),
        depth_cap: Number(currentAuthority.depth_cap), children_per_attempt: Number(currentAuthority.children_per_attempt),
        duration_minutes: Number(currentAuthority.duration_minutes), spend_wall_usd: currentAuthority.spend_wall_usd,
        signed: true,
      },
      hold_for_steering: false,
    }
    try {
      await events.dispatch({
        type: 'prompt.submit',
        prompt: 'Launch this symphony.',
        symphony: signed,
      })
      setStatus('Signed and launched. Type in this chat to steer it.')
      setAuthority({ ...currentAuthority, signed: false })
    } catch {
      setStatus('Launch did not leave this chat. Review the connection and try again.')
      setSentFrom(undefined)
    }
  }

  return (
    <section className="symphony-card" aria-label="Symphony deliberation" data-testid="symphony-deliberation">
      <header className="symphony-card__header">
        <div><span className="symphony-card__eyebrow">Deliberation</span><h3>Compose the work here</h3></div>
        <span>Draft {draft.draft_id.slice(-6)}</span>
      </header>
      <fieldset className="symphony-card__form" disabled={locked}>
      <p className="symphony-card__intro">Each draft can be signed separately. Signing starts this plan only.</p>
      <label>Desired outcome<TextArea value={objective} onChange={(event) => setObjective(event.target.value)} placeholder="What result should return to this conversation?" /></label>
      <label>Why this deserves a Symphony<TextArea value={motivation} onChange={(event) => setMotivation(event.target.value)} placeholder="What is difficult or valuable enough to justify parallel work?" /></label>
      <fieldset><legend>Recipe</legend>
        {recipe.map((step, index) => <div className="symphony-step" key={step.step_id}>
          <label>Step {index + 1}<TextField value={step.title} onChange={(event) => updateStep(index, { title: event.target.value })} placeholder="What should happen?" /></label>
          <label>Done when<TextField value={step.done_when} onChange={(event) => updateStep(index, { done_when: event.target.value })} placeholder="Observable acceptance evidence" /></label>
          <label className="symphony-check"><Toggle checked={step.search} onChange={(event) => updateStep(index, { search: event.target.checked })} /> Search node — spend may occur here</label>
          {step.search && <label>Stratagems · one named approach per line<TextArea
            value={(step.stratagems ?? []).join('\n')}
            placeholder={'Direct: simplest implementation\nTest first: acceptance tests before code'}
            onChange={(event) => updateStep(index, { stratagems: event.target.value.split('\n') })}
          /></label>}
        </div>)}
        <Button action="add" variant="bare" type="button" className="symphony-card__minor" data-tooltip-detail={recipe.length >= 12 ? 'A recipe can have up to twelve steps.' : 'Add another step to this recipe.'} disabled={recipe.length >= 12} onClick={() => setRecipe((current) => [...current, { step_id: `step-${current.length + 1}`, title: '', done_when: '', search: false }])}>Add recipe step</Button>
      </fieldset>
      <fieldset><legend>Fixed judge charters</legend>
        {charters.map((charter, index) => <div className="symphony-judge" key={charter.seat}>
          <strong>{charter.seat}</strong>
          <label>Rubric<TextArea value={charter.rubric.join('\n')} onChange={(event) => updateCharter(index, 'rubric', event.target.value)} /></label>
          <label>Required evidence<TextArea value={charter.evidence_requirements.join('\n')} onChange={(event) => updateCharter(index, 'evidence_requirements', event.target.value)} /></label>
          {charter.seat === 'performance' && <label>Precalculated metric<TextArea value={charter.metrics.join('\n')} onChange={(event) => updateCharter(index, 'metrics', event.target.value)} /></label>}
        </div>)}
      </fieldset>
      <fieldset><legend>T2 AUTHORITY — real walls</legend>
        <div className="symphony-authority">
          <label>Attempts<TextField type="number" min="1" value={authority.attempts} onChange={(event) => setAuthority({ ...authority, attempts: event.target.value === '' ? '' : event.target.valueAsNumber })} /></label>
          <label>Spend USD<TextField type="number" min="0.01" step="0.01" value={authority.spend_wall_usd} onChange={(event) => setAuthority({ ...authority, spend_wall_usd: event.target.value })} /></label>
          <label>Rounds<TextField type="number" min="1" value={authority.max_rounds} onChange={(event) => setAuthority({ ...authority, max_rounds: event.target.value === '' ? '' : event.target.valueAsNumber })} /></label>
          <label>Depth<TextField type="number" min="0" value={authority.depth_cap} onChange={(event) => setAuthority({ ...authority, depth_cap: event.target.value === '' ? '' : event.target.valueAsNumber })} /></label>
          <label>Children / attempt<TextField type="number" min="0" value={authority.children_per_attempt} onChange={(event) => setAuthority({ ...authority, children_per_attempt: event.target.value === '' ? '' : event.target.valueAsNumber })} /></label>
          <label>Minutes<TextField type="number" min="1" value={authority.duration_minutes} onChange={(event) => setAuthority({ ...authority, duration_minutes: event.target.value === '' ? '' : event.target.valueAsNumber })} /></label>
        </div>
        <label className="symphony-check symphony-sign"><Toggle disabled={invalidLimit !== null} checked={locked || authority.signed} onChange={(event) => setAuthority({ ...authority, signed: event.target.checked })} />{invalidLimit ? 'Launch limits are not set.' : <>I authorize up to {counted(authority.attempts, 'attempt')}, ${authority.spend_wall_usd}, {counted(authority.max_rounds, 'round')}, depth {authority.depth_cap}, {counted(authority.children_per_attempt, 'child', 'children')} per attempt, and {counted(authority.duration_minutes, 'minute')}.</>}</label>
      </fieldset>
      </fieldset>
      <footer className="symphony-card__footer"><span role="status">{locked ? 'Signed and running. Type in this chat to steer it.' : busy ? status : waitingFor ?? (launched === undefined ? status : 'Blocked · the reason is on the Symphony card below. Sign again to relaunch.')}</span><Button action="run" variant="primary" type="button" data-tooltip-detail={locked ? 'This Symphony is already running.' : busy ? 'Wait for this launch to finish.' : waitingFor ?? 'Launch this Symphony within the authorized limits.'} disabled={!complete || busy || locked} onClick={() => void launch()}>{locked ? 'Signed · running' : busy ? 'Launching…' : launched === undefined ? 'Sign & run Symphony' : 'Sign & run again'}</Button></footer>
    </section>
  )
}

export function SymphonyResultCard({ event }: { event: JsonObject }) {
  const result = useMemo(() => parseSymphonyResult(event), [event])
  if (result === null) return null
  return (
    <section className="symphony-card symphony-result" aria-label="Completed Symphony result" data-testid="symphony-result">
      <header className="symphony-card__header"><div><span className="symphony-card__eyebrow">Returned to chat</span><h3>Symphony complete</h3></div><span>{result.symphony_id.slice(-8)}</span></header>
      <p>{result.result}</p>
      <dl><div><dt>Own stack</dt><dd>{result.symphony_id}</dd></div><div><dt>Outcome</dt><dd>{result.launch.objective}</dd></div><div><dt>Signed wall</dt><dd>${result.launch.authority.spend_wall_usd} · {result.launch.authority.duration_minutes} min · {counted(result.launch.authority.attempts, 'attempt')}</dd></div><div><dt>Search nodes</dt><dd>{result.search_step_ids.length}</dd></div></dl>
      <p className="symphony-result__back">You are already back in the live conversation.</p>
    </section>
  )
}

export function SymphonyFeedback({ stack }: { stack: DeckStack }) {
  const packets = stack.evidence.flatMap((entry) => Array.isArray(entry.feedback_packets)
    ? entry.feedback_packets.flatMap((value) => {
        const packet = record(value)
        return packet !== null && typeof packet.charge === 'string' ? [packet] : []
      })
    : [])
  return <>{packets.map((packet) => (
    <details key={String(packet.packet_id)}>
      <summary>Judge feedback · {String(packet.title)}</summary>
      <p style={{ whiteSpace: 'pre-wrap' }}>{String(packet.charge)}</p>
    </details>
  ))}</>
}

export function SymphonyStatusCard({ stack }: { stack: DeckStack }) {
  // M3SF / M3EX-08: the chat shows the run's live state, never a stale "running".
  const blocked = stack.state === 'blocked'
  return (
    <section className="symphony-card symphony-status" data-state={stack.state} aria-label="Symphony status" data-testid="symphony-status">
      <header className="symphony-card__header">
        <div><span className="symphony-card__eyebrow">Symphony</span><h3>{blocked ? 'Blocked' : 'Running'}</h3></div>
        <span>{formatHumanUsd(stack.spend_usd)} of {formatHumanUsd(stack.launch.authority.spend_wall_usd)}</span>
      </header>
      <p role={blocked ? 'alert' : 'status'}>{blocked
        ? stack.blocked_reason ?? 'The run stopped.'
        : 'Watch progress on the Deck.'}</p>
      <SymphonyFeedback stack={stack} />
    </section>
  )
}
