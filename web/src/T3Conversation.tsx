import { useEffect, useRef, useState, type ReactNode } from 'react'
import { BoundaryCards } from './SymphonyDeck'
import { OutLoud } from './OutLoud'
import { Button } from './kit'
import {
  createHostPluginApi, getRackSnapshot, RackApiProvider, RACK_MANIFESTS,
  useRackHostSnapshot, useRackPlugin, useRackSnapshot,
} from './rack'
import { harnessClient } from './socket'
import { distinctThreadTitles } from './threadTitles'

const host = createHostPluginApi(RACK_MANIFESTS.conversation)
const api = { ...host, events: { ...host.events, getSnapshot: getRackSnapshot } }
const needsThread = 'Send a message in T3 or pick a thread in Threads first.'
type Prompt = { id: string; thread: string }

export function T3Conversation({ onBound, gate }: { onBound: (id: string | null) => void; gate: ReactNode }) {
  const snapshot = useRackHostSnapshot()
  const selected = snapshot.selectedThreadId
  const ready = selected !== null && snapshot.threads[selected]?.awaitingSnapshot === false
  const target = ready ? selected : null
  const [screen, setScreen] = useState<{url: string; load: number; generation: string} | null>(null)
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  const at = useRef<string | null>(null)
  const picked = useRef<string | null>(null)
  const cursor = useRef<string | null>(null)
  const paired = screen !== null
  const generation = screen?.generation

  useEffect(() => {
    const pick = (event: Event) => {
      at.current = null
      picked.current = (event as CustomEvent<string>).detail
      setRetry(n => n + 1)
    }
    window.addEventListener('osimos.thread.pick', pick)
    return () => window.removeEventListener('osimos.thread.pick', pick)
  }, [])

  useEffect(() => {
    if (paired && (target === null || at.current === target)) return
    let active = true
    const query = new URLSearchParams()
    if (target) query.set('thread', target)
    if (target && target === picked.current) query.set('picked', 'true')
    if (paired) query.set('paired', 'true')
    if (generation) query.set('generation', generation)
    fetch('/v1/t3/front/frame?' + query, { method: 'POST' }).then(async res => {
      const result = await res.json()
      if (!res.ok) throw new Error(result.detail || 'T3 could not start.')
      if (!active) return
      if (generation !== result.generation) cursor.current = result.prompt?.id ?? null
      at.current = result.bound ? target : null
      if (target) picked.current = null
      onBound(at.current)
      setError('')
      if (result.url) setScreen(current => ({url: result.url, load: (current?.load ?? 0) + 1, generation: result.generation}))
    }).catch((e: Error) => { if (active) { setError(e.message); onBound(null) } })
    return () => { active = false }
  }, [target, paired, generation, retry, onBound])

  useEffect(() => {
    if (!paired) return
    let active = true
    let pending = false
    async function poll() {
      if (pending) return
      pending = true
      try {
        const response = await fetch('/v1/t3/front/frame', { cache: 'no-store' })
        if (!response.ok) return
        const { running, prompt } = await response.json() as { running: boolean; prompt: Prompt | null }
        if (!active) return
        if (!running) {
          at.current = null
          setError('T3 stopped.'); onBound(null)
          return
        }
        if (!prompt || prompt.id === cursor.current) return
        // The ordinary catalog poll adds a thread created in T3 before we select it.
        const current = getRackSnapshot()
        if (!current.catalog.some(row => row.thread_id === prompt.thread && !row.archived)) return
        cursor.current = prompt.id
        at.current = prompt.thread
        onBound(prompt.thread)
        if (current.selectedThreadId !== prompt.thread) harnessClient.selectThread(prompt.thread)
        else if (!current.threads[prompt.thread]?.activeRun) harnessClient.requestSnapshot(prompt.thread)
      } finally { pending = false }
    }
    const timer = window.setInterval(() => { void poll().catch(() => undefined) }, 600)
    return () => { active = false; clearInterval(timer) }
  }, [paired, onBound])

  return <div className="t3-conversation">
    {screen && <iframe key={screen.load} title="T3" data-testid="t3-module-frame" src={screen.url}
      className="rack-plugin-frame t3-screen"
      sandbox="allow-scripts allow-same-origin allow-forms allow-modals allow-popups allow-downloads"
      allow="clipboard-read; clipboard-write; microphone" />}
    {!screen && !error && <p role="status">Opening T3…</p>}
    {error && <p role="status">{error} <Button type="button" onClick={() => {
      at.current = null; setScreen(null); setError(''); setRetry(n => n + 1)
    }}>Retry</Button></p>}
    <div className="t3-decision"><RackApiProvider api={api}><BoundaryCards /></RackApiProvider></div>
    {gate && <div className="t3-memory" hidden={!selected || !snapshot.threads[selected]?.openGate}>{gate}</div>}
  </div>
}

// This page shares the isolated Conversation origin (and its speech preferences) with Focused and Deck.
export function T3Voice() {
  const snapshot = useRackSnapshot()
  const { events } = useRackPlugin()
  const id = snapshot.selectedThreadId
  const bound = new URLSearchParams(location.search).get('voice_thread')
  const entry = snapshot.catalog.find(row => row.thread_id === id && !row.archived)
  const thread = id ? snapshot.threads[id] : null
  const draft = useRef('')
  const messageId = useRef('')
  const [words, setWords] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [speaking, setSpeaking] = useState(false)
  const panel = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const element = panel.current
    const parent = new URLSearchParams(location.search).get('rack_host')
    if (!element || !parent) return
    const notify = () => window.parent.postMessage({ type: 'osimos.voice.active', active: speaking,
      height: Math.ceil(element.getBoundingClientRect().height) }, parent)
    const observer = new ResizeObserver(notify)
    observer.observe(element)
    notify()
    return () => observer.disconnect()
  }, [speaking])
  const valid = !!entry && id === bound
  const title = (id && distinctThreadTitles(snapshot.catalog.filter(row => !row.archived)).get(id)) || 'No thread selected'
  const paused = !valid || busy || !!thread?.openGate || thread?.activeRun?.state === 'waiting_gate' || snapshot.connection !== 'connected'
  const blocked = paused || !!thread?.activeRun
  function update(text: string) {
    if (draft.current !== text) messageId.current = crypto.randomUUID()
    draft.current = text; setWords(text)
  }
  async function send() {
    if (!id || blocked || !draft.current.trim()) return
    setBusy(true)
    try {
      await events.dispatch({type: 't3.voice', thread_id: id, text: draft.current, message_id: messageId.current})
      update(''); setError('')
    } catch { setError('The voice message was not confirmed. Check the named thread before sending again.') }
    finally { setBusy(false) }
  }
  return <div className="t3-voice" ref={panel}>
    <OutLoud voiceDraft={draft} journal={valid ? thread : null}
      blocked={paused} listenBlocked={blocked}
      onDraft={update} onSend={() => void send()} onActiveChange={setSpeaking}
      targetTitle={title} />
    {!speaking && <div>Thread · {title}</div>}
    {!valid && <small>{needsThread}</small>}
    {words && <div>{words} <Button disabled={blocked} onClick={() => void send()}>Send</Button></div>}
    {error && <small role="status">{error}</small>}
  </div>
}
