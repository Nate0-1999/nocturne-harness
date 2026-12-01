import {
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react'

import {
  RACK_MANIFESTS,
  PhoneStageContext,
  RackApiProvider,
  createHostPluginApi,
  rackSelectionsEqual,
  type RackAction,
  type RackActionResult,
  type RackModuleId,
  type RackModuleManifest,
  type RackPluginApi,
  type RackQueryRequest,
  type RackQueryResult,
  type RackSelection,
  type RackSnapshot,
} from './rack'
import type { ThemeId } from './themes'
import {
  applyColorwayTokens,
  loadColorways,
  type PressedColorway,
} from './platePress.ts'
import {
  rackSnapshotForIframe,
  rackValueForIframe,
} from './rackSnapshotProjection'
import type { RackEnvelopeEvent, RackResizeEvent } from './rackEvents'
import type { SpatialSelectionContext } from './spatialSelection'
import type { AttunementTarget } from './attunement'
import type { ConversationMode } from './stageLayout'
import { connectPrivateImages, journalThumbnail } from './privateRackImage'
import { connectPrivatePreferences, privatePreferences, storePrivatePreference, subscribePrivatePreferences } from './privateRackStorage'
import { installedRackPlugins, rackPluginDocument } from './rackPlugins'
import { failureMessage, RequestFailure } from './requestFailure'

const BRIDGE_VERSION = 1
const SNAPSHOT_INTERVAL_MS = 100
const READY_MESSAGE = 'nocturne.rack.ready'
const CONNECT_MESSAGE = 'nocturne.rack.connect'

type HostMessage =
  | { type: 'snapshot'; snapshot: RackSnapshot }
  | { type: 'envelope'; event: RackEnvelopeEvent }
  | { type: 'resize'; event: RackResizeEvent }
  | { type: 'selection'; selection: RackSelection }
  | { type: 'response'; request_id: string; result: unknown }
  | { type: 'error'; request_id: string; error: string; public_message: string | null }

type RemoteMessage =
  | { type: 'dispatch'; request_id: string; action: RackAction }
  | { type: 'query'; request_id: string; request: RackQueryRequest }
  | { type: 'selection'; selection: RackSelection }

type RemoteRequestPayload =
  | { type: 'dispatch'; action: RackAction }
  | { type: 'query'; request: RackQueryRequest }

interface ConnectMessage {
  preferences?: ReturnType<typeof privatePreferences>
  type: typeof CONNECT_MESSAGE
  version: typeof BRIDGE_VERSION
  manifest: RackModuleManifest
  snapshot: RackSnapshot
  selection: RackSelection
  regression_fixture: 'M2C REGRESSION' | null
  theme: ThemeId
  colorway: PressedColorway | null
}

export function RackPluginIframe({
  manifest,
  instanceId = manifest.id,
  spatialContext = null,
  attunement = null,
  conversationMode,
  sheetMode = false,
  theme,
  isRegressionFixture = false,
}: {
  manifest: RackModuleManifest
  instanceId?: string
  spatialContext?: SpatialSelectionContext | null
  attunement?: AttunementTarget | null
  conversationMode?: ConversationMode
  sheetMode?: boolean
  theme: ThemeId
  isRegressionFixture?: boolean
}) {
  const frameRef = useRef<HTMLIFrameElement>(null)
  const phoneStage = useContext(PhoneStageContext)
  const channelRef = useRef<MessagePort | null>(null)
  const viewRef = useRef<MessagePort | null>(null)
  const spatialLayerId = spatialContext?.layer_id ?? null
  const spatialFrameId = spatialContext?.frame_id ?? null
  const spatialScope = spatialContext?.scope ?? null
  const api = useMemo(
    () => createHostPluginApi(
      manifest,
      spatialLayerId === null || spatialFrameId === null || spatialScope === null
        ? null
        : { layer_id: spatialLayerId, frame_id: spatialFrameId, scope: spatialScope },
      instanceId,
      attunement,
    ),
    [attunement, instanceId, manifest, spatialFrameId, spatialLayerId, spatialScope],
  )
  const customPlugin = installedRackPlugins.find((plugin) => plugin.id === manifest.id)
  const privateRack = !customPlugin && globalThis.location.protocol === 'https:'
  const frameOrigin = customPlugin || privateRack ? 'null' : rackFrameOrigin()
  const colorway = useMemo(() => {
    if (!theme.startsWith('pressed-')) return null
    try {
      return loadColorways(globalThis.localStorage).find((candidate) => candidate.id === theme) ?? null
    } catch {
      return null
    }
  }, [theme])

  useEffect(() => () => {
    channelRef.current?.close()
    viewRef.current?.close()
    channelRef.current = null
  }, [])

  useEffect(() => {
    let port: MessagePort | null = null
    let unsubscribe: (() => void)[] = []

    const closeBridge = () => {
      for (const stop of unsubscribe) {
        stop()
      }
      unsubscribe = []
    }

    const connect = (reply?: MessagePort) => {
      const target = frameRef.current?.contentWindow
      if (target === null || target === undefined) {
        return
      }
      if (privateRack && !reply && !channelRef.current) return
      closeBridge()
      // INCIDENT M3CP: replacing a live channel stranded the prompt acknowledgement.
      const channel = reply || channelRef.current ? null : new MessageChannel()
      port = reply ?? channelRef.current ?? channel!.port1
      channelRef.current = port
      const view = viewRef.current
      if (privateRack && view) view.onmessage = event => {
        const message = event.data
        if (message.type === 'thumbnail' && event.ports[0]) {
          const reply = event.ports[0]
          const snapshot = api.events.getSnapshot()
          const allowed = manifest.id === 'conversation' &&
            snapshot.selectedThreadId === message.threadId &&
            snapshot.threads[message.threadId]?.messages.some(
              item => item.role === 'user' && item.message_id === message.messageId && item.image,
            )
          if (allowed) {
            void journalThumbnail(message.threadId, message.messageId)
              .then(url => reply.postMessage(url), () => reply.postMessage(null))
              .finally(() => reply.close())
          } else {
            reply.postMessage(null)
            reply.close()
          }
          return
        }
        if (message.type === 'preference') {
          storePrivatePreference(message.change)
          return
        }
      }
      port.onmessage = (event: MessageEvent<RemoteMessage>) => {
        const message = event.data
        if (message.type === 'dispatch') {
          void api.events
            .dispatch(message.action)
            .then((result) => send({
              type: 'response',
              request_id: message.request_id,
              result,
            }))
            .catch((error: unknown) => sendError(message.request_id, error))
          return
        }
        if (message.type === 'query') {
          void api.query
            .query(message.request)
            .then((result) => send({
              type: 'response',
              request_id: message.request_id,
              result,
            }))
            .catch((error: unknown) => sendError(message.request_id, error))
          return
        }
        if (message.type === 'selection') {
          api.selection.select(message.selection)
        }
      }
      port.start()

      // M3HW: every store change (each streamed token, each keystroke) posted the whole rack to
      // every frame; a frame now gets the latest snapshot at once when idle, else within 100 ms.
      let lastSnapshotAt = -Infinity
      let snapshotTimer: ReturnType<typeof setTimeout> | undefined
      const withFrameLayout = (snapshot: RackSnapshot) => phoneStage ? { ...snapshot, phoneStage } : snapshot
      const pushSnapshot = () => {
        snapshotTimer = undefined
        lastSnapshotAt = performance.now()
        send({
          type: 'snapshot',
          snapshot: withFrameLayout(rackSnapshotForIframe(api.events.getSnapshot())),
        })
      }
      unsubscribe = [
        api.events.subscribeState(() => {
          if (snapshotTimer !== undefined) return
          const wait = SNAPSHOT_INTERVAL_MS - (performance.now() - lastSnapshotAt)
          if (wait <= 0) pushSnapshot()
          else snapshotTimer = setTimeout(pushSnapshot, wait)
        }),
        () => clearTimeout(snapshotTimer),
        api.events.subscribe((event) => send({ type: 'envelope', event })),
        api.events.subscribeResize((event) => send({ type: 'resize', event })),
        api.selection.subscribe(() => {
          send({ type: 'selection', selection: api.selection.getSnapshot() })
        }),
      ]

      const message: ConnectMessage = {
        ...(privateRack && reply ? { preferences: privatePreferences() } : {}),
        type: CONNECT_MESSAGE,
        version: BRIDGE_VERSION,
        manifest,
        snapshot: withFrameLayout(rackSnapshotForIframe(api.events.getSnapshot())),
        selection: api.selection.getSnapshot(),
        regression_fixture: isRegressionFixture ? 'M2C REGRESSION' : null,
        theme,
        colorway,
      }
      if (privateRack && view) {
        unsubscribe.push(subscribePrivatePreferences(change => view.postMessage({ type: 'preference', change })))
      }
      if (reply) {
        // Reply to the document that announced itself, even if the iframe has since navigated.
        reply.postMessage(message)
      } else if (channel) {
        target.postMessage(message, frameOrigin === 'null' ? '*' : frameOrigin, [channel.port2])
      } else {
        send({ type: 'snapshot', snapshot: message.snapshot })
        send({ type: 'selection', selection: message.selection })
      }
    }

    const send = (message: HostMessage) => {
      // A snapshot is projected once by rackSnapshotForIframe; walking it again cost the rack.
      port?.postMessage(message.type === 'snapshot' ? message : rackValueForIframe(message))
    }

    const sendError = (requestId: string, error: unknown) => {
      send({
        type: 'error',
        request_id: requestId,
        error: failureMessage(error, 'The request could not finish. Try again.'),
        public_message: error instanceof RequestFailure ? error.publicMessage : null,
      })
    }

    const onWindowMessage = (event: MessageEvent) => {
      const target = frameRef.current?.contentWindow
      // WALL credentials / ADR018: transfer capability only to this isolated frame.
      if (
        event.source !== target ||
        event.origin !== frameOrigin
      ) {
        return
      }
      if (
        event.data.type === READY_MESSAGE &&
        event.data.module_id === manifest.id
      ) {
        if (privateRack && (!event.ports[0] || !event.ports[1])) return
        viewRef.current?.close()
        viewRef.current = privateRack ? event.ports[1] : null
        channelRef.current?.close()
        channelRef.current = null
        connect(privateRack ? event.ports[0] : undefined)
      }
    }

    globalThis.addEventListener('message', onWindowMessage)
    // Refresh context immediately; only a newly loaded frame needs a handshake.
    connect()
    return () => {
      globalThis.removeEventListener('message', onWindowMessage)
      closeBridge()
    }
  }, [api, colorway, frameOrigin, isRegressionFixture, manifest, phoneStage, privateRack, theme])

  return (
    <iframe
      ref={frameRef}
      className="rack-plugin-frame"
      data-testid={`rack-plugin-frame-${manifest.id}`}
      title={manifest.name}
      allow={!customPlugin && manifest.id === 'conversation' ? 'microphone; autoplay' : undefined}
      sandbox={customPlugin || privateRack ? 'allow-scripts' : 'allow-scripts allow-same-origin'}
      src={customPlugin ? undefined : rackFrameUrl(manifest.id, theme, conversationMode, sheetMode)}
      srcDoc={customPlugin ? rackPluginDocument(customPlugin) : undefined}
    />
  )
}

function rackFrameUrl(
  moduleId: RackModuleId,
  theme: ThemeId,
  conversationMode?: ConversationMode,
  sheetMode = false,
): string {
  const url = new URL(globalThis.location.href)
  const fixture = url.searchParams.get('fixture')
  if (url.protocol !== 'https:') url.hostname = 'rack.localhost'
  url.pathname = url.protocol === 'https:' ? '/private-rack.html' : '/'
  url.search = ''
  url.searchParams.set('rack_module', moduleId)
  url.searchParams.set('module_version', RACK_MANIFESTS[moduleId].version)
  url.searchParams.set('rack_host', globalThis.location.origin)
  url.searchParams.set('theme', theme)
  // F164: the Farm module also shows Roots, which must take the sheet's ground there too.
  if ((moduleId === 'roots' || moduleId === 'farm') && sheetMode) url.searchParams.set('sheet', 'true')
  if (moduleId === 'conversation') {
    url.searchParams.set('conversation_mode', conversationMode ?? 'focused')
  }
  if (fixture === 'M2C REGRESSION' || fixture === 'M2G REGRESSION') {
    url.searchParams.set('fixture', fixture)
  }
  url.hash = ''
  return url.toString()
}

function rackFrameOrigin(): string {
  const url = new URL(globalThis.location.href)
  url.hostname = 'rack.localhost'
  return url.origin
}

export function RackRemoteProvider({
  moduleId,
  children,
  regressionFixtureMarker,
}: {
  moduleId: RackModuleId
  children: ReactNode
  regressionFixtureMarker?: ReactNode
}) {
  const [api, setApi] = useState<RackPluginApi | null>(null)
  const [isRegressionFixture, setIsRegressionFixture] = useState(false)
  const hostOrigin = remoteHostOrigin()

  useEffect(() => {
    let activePort: MessagePort | null = null

    const accept = (message: ConnectMessage, transferredPort: MessagePort) => {
      if (
        message.type !== CONNECT_MESSAGE ||
        message.manifest?.id !== moduleId ||
        transferredPort === undefined
      ) {
        return
      }
      activePort?.close()
      activePort = transferredPort
      if (message.preferences && viewChannel) connectPrivatePreferences(message.preferences, viewChannel.port1)
      if (viewChannel && moduleId === 'conversation') connectPrivateImages(viewChannel.port1)
      document.documentElement.dataset.theme = message.theme
      applyColorwayTokens(document.documentElement, message.colorway)
      setApi(createRemoteApi(message, transferredPort))
      setIsRegressionFixture(message.regression_fixture === 'M2C REGRESSION')
    }

    const onConnect = (event: MessageEvent<ConnectMessage>) => {
      if (event.source === globalThis.parent && event.origin === hostOrigin) {
        accept(event.data, event.ports[0])
      }
    }
    const privateChannel = globalThis.location.protocol === 'https:' ? new MessageChannel() : null
    const viewChannel = privateChannel ? new MessageChannel() : null
    if (privateChannel) {
      privateChannel.port1.onmessage = event => accept(event.data, privateChannel.port1)
    } else {
      globalThis.addEventListener('message', onConnect)
    }
    globalThis.parent.postMessage(
      { type: READY_MESSAGE, version: BRIDGE_VERSION, module_id: moduleId },
      hostOrigin,
      privateChannel && viewChannel ? [privateChannel.port2, viewChannel.port2] : [],
    )
    return () => {
      globalThis.removeEventListener('message', onConnect)
      viewChannel?.port1.close()
      privateChannel?.port1.close()
      activePort?.close()
    }
  }, [hostOrigin, moduleId])

  if (api === null) {
    return (
      <div className="rack-remote-loading" role="status">
        Linking {moduleId} module…
      </div>
    )
  }
  return (
    <RackApiProvider api={api}>
      {children}
      {isRegressionFixture ? regressionFixtureMarker : null}
    </RackApiProvider>
  )
}

function remoteHostOrigin(): string {
  const url = new URL(globalThis.location.href)
  const origin = url.searchParams.get('rack_host')
  if (url.protocol === 'https:') {
    if (url.pathname === '/private-rack.html' && origin === url.origin) return origin
    // WALL credentials / ADR018: only this private document's own HTTPS host may connect.
    throw new Error('rack frame did not receive its private host origin')
  }
  // WALL credentials / ADR018: never connect a local module to an external host.
  if (
    origin === null ||
    !/^http:\/\/(?:localhost|127\.0\.0\.1):\d+$/.test(origin) ||
    new URL(origin).port !== url.port
  ) {
    throw new Error('rack frame did not receive a valid local host origin')
  }
  return origin
}

function createRemoteApi(
  connection: ConnectMessage,
  port: MessagePort,
): RackPluginApi {
  let snapshot = connection.snapshot
  let selection = connection.selection
  let nextRequest = 0
  // A page that has just reloaded listens on the channel of the page before it. Its request ids carry
  // a mark of their own, so a late answer to that earlier page finds nobody waiting for it here.
  const page = Array.from(crypto.getRandomValues(new Uint32Array(2)), (part) => part.toString(36)).join('')
  const stateListeners = new Set<() => void>()
  const envelopeListeners = new Set<(event: RackEnvelopeEvent) => void>()
  const resizeListeners = new Set<(event: RackResizeEvent) => void>()
  const selectionListeners = new Set<() => void>()
  const pending = new Map<
    string,
    { resolve: (value: unknown) => void; reject: (error: Error) => void }
  >()

  const request = <Result,>(
    message: RemoteRequestPayload,
  ): Promise<Result> => {
    const requestId = `${connection.manifest.id}:${page}:${++nextRequest}`
    return new Promise<Result>((resolve, reject) => {
      pending.set(requestId, {
        resolve: (value) => resolve(value as Result),
        reject,
      })
      port.postMessage({ ...message, request_id: requestId })
    })
  }

  port.onmessage = (event: MessageEvent<HostMessage>) => {
    const message = event.data
    if (message.type === 'snapshot') {
      snapshot = message.snapshot
      notify(stateListeners)
    } else if (message.type === 'envelope') {
      for (const listener of envelopeListeners) {
        listener(message.event)
      }
    } else if (message.type === 'resize') {
      for (const listener of resizeListeners) {
        listener(message.event)
      }
    } else if (message.type === 'selection') {
      selection = message.selection
      notify(selectionListeners)
    } else if (message.type === 'response' || message.type === 'error') {
      const waiting = pending.get(message.request_id)
      // INCIDENT M3CP: late replies cannot settle an unrelated current request.
      if (waiting === undefined) {
        return
      }
      pending.delete(message.request_id)
      if (message.type === 'error') {
        waiting.reject(new RequestFailure(message.public_message))
      } else {
        waiting.resolve(message.result)
      }
    }
  }
  port.start()

  return {
    manifest: connection.manifest,
    events: {
      getSnapshot: () => snapshot,
      subscribeState(listener) {
        stateListeners.add(listener)
        return () => stateListeners.delete(listener)
      },
      subscribe(listener) {
        envelopeListeners.add(listener)
        return () => envelopeListeners.delete(listener)
      },
      subscribeResize(listener) {
        resizeListeners.add(listener)
        return () => resizeListeners.delete(listener)
      },
      dispatch<Action extends RackAction>(action: Action) {
        return request<RackActionResult<Action>>({ type: 'dispatch', action })
      },
    },
    query: {
      query(queryRequest) {
        return request<RackQueryResult>({ type: 'query', request: queryRequest })
      },
    },
    selection: {
      getSnapshot: () => selection,
      subscribe(listener) {
        selectionListeners.add(listener)
        return () => selectionListeners.delete(listener)
      },
      select(nextSelection) {
        if (rackSelectionsEqual(nextSelection, selection)) {
          return
        }
        selection = nextSelection
        notify(selectionListeners)
        port.postMessage({ type: 'selection', selection: nextSelection } satisfies RemoteMessage)
      },
    },
  }
}

function notify(listeners: Set<() => void>): void {
  for (const listener of listeners) {
    listener()
  }
}
