import { useEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent } from 'react'

/* eslint-disable react-refresh/only-export-components -- durable event parsers are tested beside their owning Deck */

import type {
  AssistantTranscriptMessage,
  JsonObject,
  SymphonyIntervention,
  SymphonyJudgeCharter,
  SymphonyLaunch,
  UserTranscriptMessage,
} from './protocol'
import { useRackPlugin, useRackSnapshot, type SymphonyResultPreview } from './rack'
import { failureMessage, RequestFailure } from './requestFailure'
import './assets/symphonyDeck.css'
import { WorkerContext } from './WorkerContext'
import { OutLoud } from './OutLoud'
import { ReplyReader } from './ReplyReader'
import { Button, ConfirmButton, Select, TextArea, TextField, Toggle } from './kit'
import { ExactValue, LocalTime, Money } from './ExactValue'
import { useSeenProposals } from './deckSeen'
import { attemptOutcome, deckCount, deckEvidence, record, type PendingLessons } from './deckCards'
import { agentColor } from './visualization'
import { SymphonyFeedback } from './SymphonyCards'
import { distinctThreadTitles, visibleThreadTitle } from './threadTitles'
import { projectName } from './projectPath'
import { useModelBrowser } from './ModelDevice'
import { threadModelMark } from './modelBrowser'

interface DeckAttempt {
  attempt_id: string
  state: 'running' | 'cancelled' | 'completed' | 'stopped'
  cancellation: 'none' | 'requested' | 'draining' | 'cancelled'
  follow_ups: string[]
  partial_evidence: string[]
  memories_admitted: boolean
}

export interface DeckStack {
  symphony_id: string
  state: 'running' | 'blocked' | 'completed'
  execution_kind: 'supervised'
  launch: SymphonyLaunch
  attempts: DeckAttempt[]
  timeline: string[]
  forked_from: string | null
  forked_to: string | null
  blocked_reason: string | null
  evidence: Record<string, unknown>[]
  spend_usd: string
  // F193: what the owner steered, kept beside the prompt when a later round replaces the attempts.
  steering: string[]
}

export interface ProposedResponseCard {
  thread_id: string
  thread_title: string
  proposal_run_id: string
  primary: string
  alternatives: string[]
  created_at: string
  assistant_text: string
}

function stringList(value: unknown): string[] | null {
  return Array.isArray(value) && value.every((item) => typeof item === 'string')
    ? value
    : null
}

function parseAttempt(value: unknown): DeckAttempt | null {
  const item = record(value)
  if (
    item === null || typeof item.attempt_id !== 'string' ||
    !['running', 'cancelled', 'completed', 'stopped'].includes(String(item.state)) ||
    !['none', 'requested', 'draining', 'cancelled'].includes(String(item.cancellation)) ||
    typeof item.memories_admitted !== 'boolean'
  ) return null
  const followUps = stringList(item.follow_ups)
  const partialEvidence = stringList(item.partial_evidence)
  if (followUps === null || partialEvidence === null) return null
  return {
    attempt_id: item.attempt_id,
    state: item.state as DeckAttempt['state'],
    cancellation: item.cancellation as DeckAttempt['cancellation'],
    follow_ups: followUps,
    partial_evidence: partialEvidence,
    memories_admitted: item.memories_admitted,
  }
}

export function parseDeckStack(value: JsonObject): DeckStack | null {
  if (value.event_kind !== 'symphony_state' && value.event_kind !== 'symphony_result') return null
  const attempts = Array.isArray(value.attempts) ? value.attempts.map(parseAttempt) : []
  const timeline = stringList(value.timeline)
  if (
    typeof value.symphony_id !== 'string' ||
    !['running', 'blocked', 'completed'].includes(String(value.state)) ||
    value.execution_kind !== 'supervised' || record(value.launch) === null ||
    attempts.length === 0 || attempts.some((attempt) => attempt === null) || timeline === null
  ) return null
  return {
    symphony_id: value.symphony_id,
    state: value.state as DeckStack['state'],
    execution_kind: 'supervised',
    launch: value.launch as SymphonyLaunch,
    attempts: attempts as DeckAttempt[],
    timeline,
    forked_from: typeof value.forked_from === 'string' ? value.forked_from : null,
    forked_to: typeof value.forked_to === 'string' ? value.forked_to : null,
    blocked_reason: typeof value.blocked_reason === 'string' ? value.blocked_reason : null,
    evidence: Array.isArray(value.evidence) ? value.evidence.flatMap((item) => {
      const parsed = record(item)
      return parsed === null ? [] : [parsed]
    }) : [],
    spend_usd: typeof value.spend_usd === 'string' ? value.spend_usd : '0',
    steering: [...new Set((Array.isArray(value.interventions) ? value.interventions : []).flatMap((item) => {
      const parsed = record(item)
      return parsed?.kind === 'clarification' && typeof parsed.instruction === 'string' ? [parsed.instruction] : []
    }))],
  }
}

export function latestDeckStacks(messages: AssistantTranscriptMessage[]): DeckStack[] {
  const latest = new Map<string, DeckStack>()
  for (const message of messages) {
    for (const event of message.events) {
      const stack = parseDeckStack(event)
      if (stack !== null) {
        const prior = latest.get(stack.symphony_id)
        if (prior !== undefined && prior.state !== 'running' && stack.state === 'running') continue
        latest.set(stack.symphony_id, stack)
      }
    }
  }
  return [...latest.values()].reverse()
}

export function proposedResponseCards(
  snapshot: ReturnType<typeof useRackSnapshot>,
): ProposedResponseCard[] {
  // FL-205: a card names its thread as the thread list does.
  const titles = distinctThreadTitles(snapshot.catalog.filter((entry) => !entry.archived))
  const latest = new Map(snapshot.catalog.flatMap((entry): [string, ProposedResponseCard][] => {
    const proposal = entry.proposed_response
    // M3W5B-38: an archived thread is closed; its last answer no longer waits on the Deck.
    if (proposal === null || proposal === undefined || entry.archived) return []
    return [[entry.thread_id, {
      thread_id: entry.thread_id,
      thread_title: titles.get(entry.thread_id) ?? visibleThreadTitle(entry.title),
      proposal_run_id: proposal.proposal_run_id,
      primary: proposal.primary,
      alternatives: proposal.alternatives,
      created_at: proposal.created_at,
      assistant_text: proposal.assistant_text,
    }]]
  }))
  const archived = new Set(snapshot.catalog.filter((entry) => entry.archived).map((entry) => entry.thread_id))
  for (const [threadId, thread] of Object.entries(snapshot.threads)) {
    if (thread.awaitingSnapshot) continue
    latest.delete(threadId)
    if (archived.has(threadId)) continue
    const fired = new Set(
      thread.messages
        .filter((message): message is UserTranscriptMessage => (
          message.role === 'user' && message.run_id !== null
        ))
        .map((message) => message.proposed_response?.proposal_run_id)
        .filter((runId): runId is string => typeof runId === 'string'),
    )
    for (const message of thread.messages) {
      if (message.role !== 'assistant' || message.partial) continue
      for (const event of message.events) {
        if (
          event.event_kind !== 'proposed_response' ||
          event.proposal_run_id !== message.run_id ||
          fired.has(message.run_id) ||
          typeof event.primary !== 'string' ||
          !Array.isArray(event.alternatives) ||
          !event.alternatives.every((alternative) => typeof alternative === 'string') ||
          typeof event.created_at !== 'string' || Number.isNaN(Date.parse(event.created_at))
        ) continue
        latest.set(threadId, {
          thread_id: threadId,
          thread_title: titles.get(threadId) ?? `Thread ${threadId.slice(-6)}`,
          proposal_run_id: message.run_id,
          primary: event.primary.trim(),
          alternatives: event.alternatives.map((alternative) => alternative.trim()),
          created_at: event.created_at,
          assistant_text: message.content,
        })
      }
    }
  }
  return [...latest.values()].sort((left, right) => (
    Date.parse(left.created_at) - Date.parse(right.created_at) ||
    left.proposal_run_id.localeCompare(right.proposal_run_id)
  ))
}

function pendingBoundaryCards(snapshot: ReturnType<typeof useRackSnapshot>) {
  const selected = snapshot.selectedThreadId === null
    ? null
    : snapshot.threads[snapshot.selectedThreadId]
  const waiting = selected?.activeRun?.state === 'waiting_gate' ? selected.activeRun.run_id : null
  return (selected?.messages ?? []).flatMap((message) => (
    message.role === 'assistant' ? message.events.filter((event, index, all) => (
      event.event_kind === 'boundary_card' && event.decision === 'owner_action' &&
      (event.wall !== 'spend' ? (
        // F198: a wall card shows while its run waits on it; answered, it leaves the Deck.
        event.run_id === waiting && !all.slice(index + 1).some((later) => later.card_id === event.card_id)
      ) : !all.slice(index + 1).some((later) => (
        later.event_kind === 'boundary_card' && later.wall === 'spend' && later.run_id === event.run_id
      )))
    )) : []
  ))
}

/** The open thread's boundary cards and their answers. The Deck draws them, and so does the T3
 * module (M8TS): a crossing asked for from T3 is answered where the owner is looking. */
export function BoundaryCards({ onFailure }: { onFailure: (message: string) => void }) {
  const boundaries = pendingBoundaryCards(useRackSnapshot())
  const { events } = useRackPlugin()
  const [deciding, setDeciding] = useState(false)
  const decide = (card: (typeof boundaries)[number], decision: 'allowed_once' | 'allowed_thread' | 'denied') => {
    setDeciding(true)
    void events.dispatch({ type: 'boundary.decide', run_id: String(card.run_id), decision })
      .catch((error: unknown) => onFailure(failureMessage(error, 'The card was not answered. Keep your reply and try again.')))
      .finally(() => setDeciding(false))
  }
  return boundaries.map((card) => (
    <article className="deck-proposal-card" data-testid="boundary-card" key={String(card.run_id)}>
      <h2>{card.wall === 'spend' ? 'Spend boundary · paused' : `Workspace boundary · ${String(card.wall)}`}</h2>
      <p>{String(card.reason)}</p>
      {card.wall === 'spend' ? (
        <>
          <p>{String(card.action)}</p>
          <small>{String(card.judge)} · {String(card.policy)} · owner action required</small>
        </>
      ) : (
        <footer>
          <small>{String(card.judge)} · {String(card.policy)}</small>
          <Button action="approve" type="button" disabled={deciding} data-testid="boundary-allow-once"
            data-tooltip-detail="Let this request cross this wall; the next one asks again."
            onClick={() => decide(card, 'allowed_once')}>Allow once</Button>
          <Button action="approve" type="button" disabled={deciding} data-testid="boundary-allow-thread"
            data-tooltip-detail="Let every request in this thread cross this wall."
            onClick={() => decide(card, 'allowed_thread')}>Allow for this thread</Button>
          <Button action="deny" type="button" disabled={deciding} data-testid="boundary-deny"
            data-tooltip-detail="Stop this request; nothing crosses the wall."
            onClick={() => decide(card, 'denied')}>Deny</Button>
        </footer>
      )}
    </article>
  ))
}

export function SymphonyDeck() {
  const snapshot = useRackSnapshot()
  const { events } = useRackPlugin()
  const selected = snapshot.selectedThreadId === null
    ? null
    : snapshot.threads[snapshot.selectedThreadId]
  const stacks = useMemo(() => latestDeckStacks(
    (selected?.messages ?? []).filter(
      (message): message is AssistantTranscriptMessage => message.role === 'assistant',
    ),
  ), [selected?.messages])
  const seen = useSeenProposals()
  const selectedModel = snapshot.selectedThreadId === null ? null : selected?.resolvedModel ??
    snapshot.catalog.find((entry) => entry.thread_id === snapshot.selectedThreadId)?.model ?? null
  const browser = useModelBrowser(snapshot.selectedThreadId, selectedModel)
  // FL-205: the project and model marks the thread list shows for the same thread.
  const marks = (threadId: string) => {
    const entry = snapshot.catalog.find((candidate) => candidate.thread_id === threadId)
    return entry === undefined ? null : `${projectName(entry)} · ${threadModelMark(
      browser, entry, threadId === snapshot.selectedThreadId ? { model: selectedModel } : null,
    )}`
  }
  const cards = useMemo(() => proposedResponseCards(snapshot).filter((card) => !seen.has(card.proposal_run_id)), [snapshot, seen])
  const boundaries = pendingBoundaryCards(snapshot)
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [locallyFired, setLocallyFired] = useState<Set<string>>(() => new Set())
  const [undo, setUndo] = useState<{ card: ProposedResponseCard; text: string } | null>(null)
  const [status, setStatus] = useState('')
  const [opening, setOpening] = useState(false)
  const timer = useRef<number | null>(null)
  const visibleCards = cards.filter((card) => !locallyFired.has(card.proposal_run_id))
  const lessonIds = useMemo(() => new Set(stacks.flatMap(stack => stack.evidence.flatMap(entry =>
    Array.isArray(entry.queue_cards) ? entry.queue_cards.map(card => record(card)?.item_uid) : [],
  )).filter((id): id is string => typeof id === 'string')), [stacks])
  const [pendingLessons, setPendingLessons] = useState<PendingLessons>(null)
  useEffect(() => {
    if (!lessonIds.size) return
    let active = true
    let timer: ReturnType<typeof setTimeout>
    async function refresh() {
      try {
        const result = await events.dispatch({ type: 'queue.load', birthplace: 'symphony' })
        const queue = record(result)?.cards
        if (active && Array.isArray(queue)) setPendingLessons(queue.map(card => record(card)?.item_uid)
          .filter((id): id is string => typeof id === 'string'))
      } catch { if (active) setPendingLessons('unavailable') }
      if (active) timer = setTimeout(refresh, 5000)
    }
    void refresh()
    return () => { active = false; clearTimeout(timer) }
  }, [events, lessonIds])
  const waitingCards = visibleCards.length + boundaries.length
  const totalCards = waitingCards + stacks.length

  useEffect(() => () => {
    if (timer.current !== null) globalThis.clearTimeout(timer.current)
  }, [])

  function recall() {
    if (undo === null) return
    if (timer.current !== null) globalThis.clearTimeout(timer.current)
    timer.current = null
    setLocallyFired((current) => {
      const next = new Set(current)
      next.delete(undo.card.proposal_run_id)
      return next
    })
    setStatus(`Recalled before sending to ${undo.card.thread_title}.`)
    setUndo(null)
  }

  // Codex M3W5A-04: the queue advanced, then "Nothing sent" came back. Enter now opens the
  // card's conversation and waits for it before advancing; any failure says why.
  async function threadReady(threadId: string) {
    if (events.getSnapshot().selectedThreadId !== threadId) {
      await events.dispatch({ type: 'thread.select', thread_id: threadId })
    }
    for (let waited = 0; ; waited += 100) {
      const current = events.getSnapshot()
      if (current.connection !== 'connected') {
        throw new RequestFailure('Nocturne is reconnecting. Wait for the connection and send again.')
      }
      if (current.selectedThreadId === threadId && current.threads[threadId]?.awaitingSnapshot === false) return
      if (waited >= 15_000) throw new RequestFailure('The conversation did not finish opening. Open it and send again.')
      await new Promise((resolve) => globalThis.setTimeout(resolve, 100))
    }
  }

  async function fire(card: ProposedResponseCard) {
    const text = (drafts[card.proposal_run_id] ?? card.primary).trim()
    if (!text || undo !== null || opening) return
    const why = (error: unknown) => failureMessage(error, 'The reply was not sent. Keep your draft and try again.')
    setOpening(true)
    setStatus(`Opening ${card.thread_title}…`)
    try {
      await threadReady(card.thread_id)
    } catch (error) {
      setStatus(`Nothing sent to ${card.thread_title}: ${why(error)}.`)
      return
    } finally {
      setOpening(false)
    }
    setLocallyFired((current) => new Set(current).add(card.proposal_run_id))
    setStatus(`Next up: ${visibleCards.find((candidate) => (
      candidate.proposal_run_id !== card.proposal_run_id
    ))?.thread_title ?? 'queue clear'}.`)
    setUndo({ card, text })
    timer.current = globalThis.setTimeout(() => {
      timer.current = null
      void threadReady(card.thread_id).then(() => events.dispatch({
        type: 'prompt.submit',
        prompt: text,
        proposed_response: { proposal_run_id: card.proposal_run_id },
      })).then(() => {
        setStatus(`Fired to ${card.thread_title}.`)
        setUndo(null)
      }).catch((error: unknown) => {
        setLocallyFired((current) => {
          const next = new Set(current)
          next.delete(card.proposal_run_id)
          return next
        })
        setStatus(`Nothing sent to ${card.thread_title}: ${why(error)}.`)
        setUndo(null)
      })
    }, 6_000)
  }

  return (
    <section className="symphony-deck" data-testid="symphony-deck">
      <header className="symphony-deck__header">
        <div><p>Conductor channel</p><h1>The Deck</h1></div>
        <span>{deckCount(stacks, waitingCards, lessonIds, pendingLessons)}</span>
      </header>
      <p className="symphony-deck__rule" title="The longest-waiting reply stays first. Browse freely; steer the conductor here. Workers are never directly addressable.">Reply to steer the conductor.</p>
      <BoundaryCards onFailure={setStatus} />
      {visibleCards.length === 0 ? (
        totalCards === 0 && <p className="symphony-deck__empty" data-testid="deck-empty">Run a Symphony to receive replies for review.</p>
      ) : (
        <div className="deck-proposal-queue" data-testid="deck-proposal-queue">
          {visibleCards.map((card, index) => (
            <ProposedResponseCardView
              key={card.proposal_run_id}
              card={card}
              marks={marks(card.thread_id)}
              primary={index === 0}
              draft={drafts[card.proposal_run_id] ?? card.primary}
              fireDisabled={undo !== null || opening}
              onDraft={(value) => setDrafts((current) => ({
                ...current,
                [card.proposal_run_id]: value,
              }))}
              onFire={() => void fire(card)}
            />
          ))}
        </div>
      )}
      {undo !== null && (
        <aside className="deck-undo" role="status" data-testid="deck-undo">
          <span>Firing to {undo.card.thread_title} in 6 seconds.</span>
          <Button action="restore" type="button" onClick={recall}>Undo</Button>
        </aside>
      )}
      <p className="deck-status" role="status">{status}</p>
      {snapshot.selectedThreadId === null ? (
        <p className="symphony-deck__empty">Select a conversation to see its Symphony lineages.</p>
      ) : stacks.length > 0 && (
        <div className="symphony-deck__stacks" aria-label="Symphony steering">
          {stacks.map((stack) => <DeckStackCard key={stack.symphony_id} stack={stack} />)}
        </div>
      )}
    </section>
  )
}

function ProposedResponseCardView({
  card,
  marks,
  primary,
  draft,
  fireDisabled,
  onDraft,
  onFire,
}: {
  card: ProposedResponseCard
  marks: string | null
  primary: boolean
  draft: string
  fireDisabled: boolean
  onDraft: (value: string) => void
  onFire: () => void
}) {
  const composerRef = useRef<HTMLTextAreaElement>(null)
  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing) return
    event.preventDefault()
    onFire()
  }

  return (
    <article
      className="deck-proposal"
      data-primary={primary ? 'true' : 'false'}
      data-testid={`deck-proposal-${card.proposal_run_id}`}
      // FL-102 / F179: each card wears its agent's colour, the one the work views draw it in.
      style={{ '--kit-edge': agentColor(card.thread_id) } as CSSProperties}
    >
      <header>
        <div>
          <span>{primary ? 'Longest waiting' : 'Waiting'}</span>
          <h2>{card.thread_title}</h2>
          {marks !== null && <p className="deck-proposal__marks" data-testid="deck-marks">{marks}</p>}
        </div>
        <LocalTime value={card.created_at} />
      </header>
      <p className="deck-proposal__answer">{card.assistant_text}</p>
      <ReplyReader id={`deck:${card.proposal_run_id}`} text={card.assistant_text} />
      {card.alternatives.length > 0 && (
        <div className="deck-alternatives" aria-label="Alternative replies">
          {card.alternatives.map((alternative) => (
            <Button key={alternative} type="button" onClick={() => onDraft(alternative)}>
              {alternative}
            </Button>
          ))}
        </div>
      )}
      <label>
        <span>{card.primary ? 'Proposed response · edit freely' : 'No reply proposed · write yours'}</span>
        <TextArea
          ref={composerRef}
          data-testid={`deck-reply-${card.proposal_run_id}`}
          value={draft}
          rows={3}
          maxLength={4_000}
          onChange={(event) => onDraft(event.target.value)}
          onKeyDown={onKeyDown}
        />
      </label>
      <footer>
        {primary && <OutLoud field={composerRef} response={card.assistant_text}
          onSend={onFire}
          responseId={card.proposal_run_id} blocked={fireDisabled}
          replaceDraft={draft === card.primary} onDraft={onDraft} />}
        <small>Enter fires · Shift+Enter adds a line</small>
        <Button action="send" variant="primary" type="button" disabled={fireDisabled || !draft.trim()} onClick={onFire}>
          Send reply
        </Button>
      </footer>
    </article>
  )
}

function SymphonyResult({ id }: { id: string }) {
  const { events } = useRackPlugin()
  const [preview, setPreview] = useState<SymphonyResultPreview | null>(null)
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)

  const answer = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const target = answer.current
    if (busy || !target) return
    const observer = new IntersectionObserver(([entry]) => {
      observer.disconnect()
      if (entry.intersectionRatio < 0.9999) target.scrollIntoView({ block: 'center', inline: 'nearest' })
    })
    observer.observe(target)
    return () => observer.disconnect()
  }, [busy])

  async function review(approved?: SymphonyResultPreview['review']) {
    setBusy(true)
    try {
      const result = await events.dispatch({ type: 'symphony.result', symphony_id: id, approved })
      setPreview(result)
      setStatus(result.message)
    } catch {
      setPreview(null)
      setStatus('Could not verify the result. Check the original project and its Symphony branch, then review again.')
    } finally {
      setBusy(false)
    }
  }

  return <section aria-label="Project result" className="symphony-result">
    <Button type="button" disabled={busy} onClick={() => void review()}>Review result for project</Button>
    {preview && <>
      <p>Result <code>symphony/{id}</code></p>
      <p>Project <code>{preview.review.project}</code> · {preview.review.branch || 'No branch selected'}</p>
      <pre>{preview.files || 'No file changes.'}</pre>
    </>}
    {(busy || preview || status) && <div ref={answer} className="symphony-result__answer">
      {preview && !preview.message && <>
        <p>Bring the judged result into {preview.review.branch}? This advances it from <ExactValue raw={preview.review.head}>current commit</ExactValue> to <ExactValue raw={preview.review.commit}>reviewed commit</ExactValue>.</p>
        <Button type="button" disabled={busy} onClick={() => void review(preview.review)}>Yes, bring in result</Button>
        <Button type="button" disabled={busy} onClick={() => {
          setPreview(null)
          setStatus('Kept on the Symphony branch. The project was left as it was.')
        }}>No, keep on branch</Button>
      </>}
      <p role="status">{busy ? 'Checking the project…' : status}</p>
    </div>}
  </section>
}

function DeckStackCard({ stack }: { stack: DeckStack }) {
  const { events, selection } = useRackPlugin()
  const batches = new Map<string, string>()
  let winner: string | undefined
  for (const entry of stack.evidence) {
    if (typeof entry.winner_attempt_id === 'string') winner = entry.winner_attempt_id
    if (winner && Array.isArray(entry.queue_cards) && typeof entry.batch_uid === 'string') {
      batches.set(winner, entry.batch_uid)
    }
  }
  const running = stack.attempts.filter((attempt) => attempt.state === 'running')
  const [attemptId, setAttemptId] = useState(running[0]?.attempt_id ?? '')
  const selectedAttemptId = running.some((attempt) => attempt.attempt_id === attemptId)
    ? attemptId : running[0]?.attempt_id ?? ''
  const [instruction, setInstruction] = useState('')
  const [seat, setSeat] = useState<SymphonyJudgeCharter['seat']>('motivation')
  const currentCharter = stack.launch.judge_charters.find((charter) => charter.seat === seat)
  const [rubric, setRubric] = useState(currentCharter?.rubric[0] ?? '')
  const [evidence, setEvidence] = useState(currentCharter?.evidence_requirements[0] ?? '')
  const [metric, setMetric] = useState(currentCharter?.metrics[0] ?? '')
  const [signed, setSigned] = useState(false)
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)
  const [contextAttempt, setContextAttempt] = useState<string | null>()

  function chooseSeat(next: SymphonyJudgeCharter['seat']) {
    const charter = stack.launch.judge_charters.find((candidate) => candidate.seat === next)
    setSeat(next)
    setRubric(charter?.rubric[0] ?? '')
    setEvidence(charter?.evidence_requirements[0] ?? '')
    setMetric(charter?.metrics[0] ?? '')
    setSigned(false)
  }

  // F193: a clarification is called logged only once the conductor's own record holds it.
  const [logging, setLogging] = useState<{ instruction: string; success: string } | null>(null)
  const shownStatus = logging === null ? status
    : stack.steering.includes(logging.instruction) ? logging.success
      : stack.state !== 'running' ? 'Not logged: the Symphony ended before the conductor read the clarification.'
        : 'Sent; waiting for the conductor to log it…'

  async function intervene(intervention: SymphonyIntervention, success: string) {
    if (busy) return
    setBusy(true)
    setLogging(null)
    setStatus('Sending to the conductor…')
    try {
      await events.dispatch({ type: 'symphony.intervene', intervention })
      if (intervention.kind === 'clarification') {
        setLogging({ instruction: intervention.instruction, success })
      } else {
        setStatus(success)
      }
      setInstruction('')
    } catch {
      setStatus('The intervention stayed local. Check the connection and try again.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <article className="deck-stack" data-state={stack.state}>
      <header>
        <div><span>{stack.state}</span><h2>{stack.launch.objective}</h2></div>
        <ExactValue raw={stack.symphony_id}>Run</ExactValue>
      </header>
      {stack.state === 'completed' && <SymphonyResult key={stack.symphony_id} id={stack.symphony_id} />}
      {stack.steering.length > 0 && (
        <dl className="deck-lineage" aria-label="Steering">
          {stack.steering.map((line, index) => <div key={index}><dt>Steering</dt><dd>{line}</dd></div>)}
        </dl>
      )}
      {(stack.forked_from !== null || stack.forked_to !== null) && (
        <dl className="deck-lineage">
          {stack.forked_from !== null && <div><dt>Forked from</dt><dd><ExactValue raw={stack.forked_from}>Parent run</ExactValue></dd></div>}
          {stack.forked_to !== null && <div><dt>Continue in</dt><dd><ExactValue raw={stack.forked_to}>Child run</ExactValue></dd></div>}
        </dl>
      )}
      {stack.state === 'blocked' && (
        <aside className="deck-demand" role="alert">
          <strong>Owner demand</strong>
          <p>{stack.blocked_reason}</p>
          {stack.forked_to !== null && <p>The signed parent is append-only. Continue in <ExactValue raw={stack.forked_to}>the child run</ExactValue>.</p>}
        </aside>
      )}
      <div className="deck-attempts">
        {stack.attempts.map((attempt, index) => {
          const outcome = attemptOutcome(attempt, stack.evidence)
          return <div className="deck-attempt" key={attempt.attempt_id} data-state={outcome}>
            <div><Button type="button" onClick={() => setContextAttempt(
              contextAttempt === attempt.attempt_id ? undefined : attempt.attempt_id
            )}><ExactValue raw={attempt.attempt_id}>Attempt {index + 1}</ExactValue></Button><span>{outcome}</span></div>
            <small>{attempt.partial_evidence.length} evidence mark(s) · {attempt.memories_admitted
              ? <Button type="button" onClick={() => selection.select({
                kind: 'module', id: 'palace_queue', batch_uid: batches.get(attempt.attempt_id),
              })}>Memories queued for review</Button>
              : 'memories not admitted'}</small>
            {attempt.follow_ups.map((followUp, index) => <p key={index}>Follow-up: {followUp}</p>)}
            {stack.state === 'running' && attempt.state === 'running' && (
              <ConfirmButton action="stop" iconOnly variant="danger" type="button" disabled={busy}
                question={`Stop attempt ${attempt.attempt_id}?`} lost="It cannot be started again; what it gathered so far is kept."
                onConfirm={() => void intervene({
                  kind: 'cancel_attempt', symphony_id: stack.symphony_id,
                  attempt_id: attempt.attempt_id,
                }, `${attempt.attempt_id} cancelled after draining.`)}>Stop attempt</ConfirmButton>
            )}
          </div>
        })}
      </div>
      <Button type="button" aria-expanded={contextAttempt === null}
        onClick={() => setContextAttempt(contextAttempt === null ? undefined : null)}>
        Worker memories
      </Button>
      {contextAttempt !== undefined && <WorkerContext
        symphonyId={stack.symphony_id} attemptId={contextAttempt} />}
      <p>Measured spend: <Money value={stack.spend_usd} /> / <Money value={stack.launch.authority.spend_wall_usd} /></p>
      <SymphonyFeedback stack={stack} />
      {deckEvidence(stack.evidence).map((entry, index) => (
        typeof entry.worker_id === 'string' && typeof entry.location === 'string' ? <details key={index}>
          <summary>Worker evidence · {entry.location.split('/').at(-1)}</summary>
          <dl className="deck-lineage">
            <div><dt>Folder</dt><dd>{entry.location}</dd></div>
            <div><dt>Model policy</dt><dd>{String(entry.model_policy)}</dd></div>
            <div><dt>Process</dt><dd>{String(entry.pid)}</dd></div>
            <div><dt>Accepted commit</dt><dd><ExactValue raw={String(entry.accepted_commit)}>View commit</ExactValue></dd></div>
          </dl>
        </details> : <details key={index}>
          <summary>{Array.isArray(entry.queue_cards) ? 'Lessons queued for review' : Array.isArray(entry.verdicts) ? 'Judge verdicts' : 'Run evidence'}</summary>
          {Array.isArray(entry.queue_cards) ? entry.queue_cards.map((value, lessonIndex) => {
            const candidate = record(record(value)?.candidate)
            return typeof candidate?.body === 'string' && <p key={lessonIndex}>{candidate.body}</p>
          }) : Array.isArray(entry.verdicts) ? entry.verdicts.map((value, seatIndex) => {
            const verdict = record(value)
            return verdict === null ? null : <p key={seatIndex}>
              <strong>{String(verdict.seat)} · {String(verdict.outcome)}</strong><br />
              {String(verdict.rationale)}
            </p>
          }) : <pre>{JSON.stringify(entry, null, 2)}</pre>}
        </details>
      ))}
      {stack.state === 'running' && (
        <div className="deck-controls">
          <fieldset>
            <legend>Clarify inside the signed charge</legend>
            <label>Attempt<Select value={selectedAttemptId} onChange={(event) => setAttemptId(event.target.value)}>
              {running.map((attempt) => <option key={attempt.attempt_id}>{attempt.attempt_id}</option>)}
            </Select></label>
            <label>Follow-up<TextArea value={instruction} onChange={(event) => setInstruction(event.target.value)} /></label>
            <Button type="button" disabled={busy || selectedAttemptId === '' || instruction.trim() === ''} onClick={() => void intervene({
              kind: 'clarification', symphony_id: stack.symphony_id,
              attempt_id: selectedAttemptId, instruction: instruction.trim(),
            }, 'Clarification logged without changing the charge.')}>Log clarification</Button>
          </fieldset>
          <fieldset>
            <legend>Change a charter by forking</legend>
            <label>Judge seat<Select value={seat} onChange={(event) => chooseSeat(event.target.value as SymphonyJudgeCharter['seat'])}>
              <option value="motivation">motivation</option><option value="implementation">implementation</option><option value="performance">performance</option>
            </Select></label>
            <label>New rubric<TextField value={rubric} onChange={(event) => setRubric(event.target.value)} /></label>
            <label>Required evidence<TextField value={evidence} onChange={(event) => setEvidence(event.target.value)} /></label>
            {seat === 'performance' && <label>Metric<TextField value={metric} onChange={(event) => setMetric(event.target.value)} /></label>}
            <label className="deck-sign"><Toggle checked={signed} onChange={(event) => setSigned(event.target.checked)} /> Sign a new fork; never rewrite this stack</label>
            <Button variant="primary" type="button" disabled={busy || !signed || rubric.trim() === '' || evidence.trim() === '' || (seat === 'performance' && metric.trim() === '')} onClick={() => void intervene({
              kind: 'charter_change', symphony_id: stack.symphony_id, fork_signed: true,
              charter: {
                seat, rubric: [rubric.trim()], evidence_requirements: [evidence.trim()],
                metrics: seat === 'performance' ? [metric.trim()] : [],
              },
            }, 'Fork created. Follow the new lineage card.')}>Sign & fork</Button>
          </fieldset>
          <p>The judges release completion after inspecting the work.</p>
        </div>
      )}
      <p className="deck-status" role="status">{shownStatus}</p>
    </article>
  )
}
