// The published app still reads its original keys when the operator goes back.
const settled = 'osimos.storage-migration.v1'
const keys = new Set([
  'stage.sheet-mode.v1', 'spend-strip.open.v1', 'stage.attunement-picks.v1',
  'deck.seen.v1', 'colorways.v1', 'rack.layout.v1', 'rack.saved-set.v1',
  'rack.plugins.v1', 'stage.opening-camera.v1', 'theme.v1',
  'farm.farm-look.v1', 'roots.farm-look.v1',
  ...[2, 3, 4, 5].flatMap(version => [
    `stage.layout.v${version}`, `stage.saved-set.v${version}`,
  ]),
])
const scopes = ['seen-incomplete-save.', 'injection.thread.', 'out-loud:', 'reading-rate:']

export function migrateStorage(storage: Storage) {
  if (storage.getItem(settled) !== null) return
  const previous = 'nocturne.'
  for (const key of Object.keys(storage)) {
    if (!key.startsWith(previous)) continue
    const suffix = key.slice(previous.length)
    if (!keys.has(suffix) && !scopes.some(scope => suffix.startsWith(scope))) continue
    const next = 'osimos.' + suffix
    const value = storage.getItem(key)
    if (value !== null && storage.getItem(next) === null) {
      storage.setItem(next, value)
      if (storage.getItem(next) !== value) return
    }
  }
  storage.setItem(settled, '1')
}

// Run before the rack registry reads installed plugins during module initialization.
if (typeof window !== 'undefined') {
  for (const store of ['localStorage', 'sessionStorage'] as const) {
    try { migrateStorage(window[store]) } catch { /* Retry when storage is writable. */ }
  }
}
