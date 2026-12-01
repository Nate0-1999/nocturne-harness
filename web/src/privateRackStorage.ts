// An opaque bundled module gets a mirror of its private rack preferences, never host storage.
type Area = 'localStorage' | 'sessionStorage'
type Preference = { area: Area; key: string; value: string | null }
type Snapshot = Record<Area, Record<string, string>>
const prefix = 'nocturne.private-rack.pref:'
const areas = ['localStorage', 'sessionStorage'] as const
const localChange = 'nocturne-private-preference'

export function privatePreferences(): Snapshot {
  const snapshot: Snapshot = { localStorage: Object.create(null), sessionStorage: Object.create(null) }
  for (const area of areas) {
    const storage = globalThis[area]
    for (let i = 0; i < storage.length; i++) {
      const key = storage.key(i)
      if (key?.startsWith(prefix)) snapshot[area][key.slice(prefix.length)] = storage.getItem(key)!
    }
  }
  return snapshot
}

export function storePrivatePreference(change: Preference) {
  if (!areas.includes(change.area) || typeof change.key !== 'string' ||
      (change.value !== null && typeof change.value !== 'string')) return
  const area = globalThis[change.area]
  const key = prefix + change.key
  if (change.value === null) area.removeItem(key)
  else area.setItem(key, change.value)
  globalThis.dispatchEvent(new CustomEvent(localChange, { detail: change }))
}

export function subscribePrivatePreferences(send: (change: Preference) => void) {
  const local = (e: Event) => send((e as CustomEvent<Preference>).detail)
  const remote = (e: StorageEvent) => {
    if (e.key?.startsWith(prefix)) {
      const area = e.storageArea === globalThis.sessionStorage ? 'sessionStorage' : 'localStorage'
      send({ area, key: e.key.slice(prefix.length), value: e.newValue })
    }
  }
  addEventListener(localChange, local)
  addEventListener('storage', remote)
  return () => {
    removeEventListener(localChange, local)
    removeEventListener('storage', remote)
  }
}

const mirrors = { localStorage: new Map<string, string>(), sessionStorage: new Map<string, string>() }
let notify: ((change: Preference) => void) | undefined

export function connectPrivatePreferences(snapshot: Snapshot, port: MessagePort) {
  for (const area of areas) {
    mirrors[area].clear()
    for (const [key, value] of Object.entries(snapshot[area])) mirrors[area].set(key, value)
  }
  notify = change => port.postMessage({ type: 'preference', change })
  port.start()
  port.addEventListener('message', ({ data }) => {
    if (data.type !== 'preference') return
    const { area, key, value } = data.change as Preference
    const values = mirrors[area]
    const oldValue = values.get(key) ?? null
    if (value === oldValue) return
    if (value === null) values.delete(key)
    else values.set(key, value)
    dispatchEvent(new StorageEvent('storage', { key, oldValue, newValue: value }))
  })
}

if (globalThis.origin === 'null' && globalThis.location.pathname === '/private-rack.html') {
  for (const area of areas) {
    const values = mirrors[area]
    const storage: Storage = {
      get length() { return values.size },
      key: (index: number) => [...values.keys()][index] ?? null,
      getItem: (key: string) => values.get(key) ?? null,
      setItem(key, value) {
        values.set(key, String(value))
        notify?.({ area, key, value: String(value) })
      },
      removeItem(key) {
        values.delete(key)
        notify?.({ area, key, value: null })
      },
      clear: () => { for (const key of values.keys()) storage.removeItem(key) },
    }
    Object.defineProperty(globalThis, area, { value: storage })
  }
}
