import assert from 'node:assert/strict'
import test from 'node:test'
import { migrateStorage } from '../src/storageMigration.ts'

class BrowserStorage {
  getItem(key) { return this[key] ?? null }
  setItem(key, value) { this[key] = value }
}

/** SPEC B.6 / M8ON: the published browser profile remains usable after the first Osimos load. */
test('only known settings migrate and a removed preference stays removed on reload', () => {
  const storage = new BrowserStorage()
  for (const suffix of ['stage.layout.v5', 'rack.plugins.v1', 'reading-rate:machine', 'foreign']) {
    storage.setItem('nocturne.' + suffix, 'original')
  }
  storage.setItem('osimos.reading-rate:machine', '')
  migrateStorage(storage)
  assert.equal(storage.getItem('osimos.stage.layout.v5'), 'original')
  assert.equal(storage.getItem('osimos.rack.plugins.v1'), 'original')
  assert.equal(storage.getItem('osimos.reading-rate:machine'), '')
  assert.equal(storage.getItem('osimos.foreign'), null)
  delete storage['osimos.stage.layout.v5']
  migrateStorage(storage)
  assert.equal(storage.getItem('osimos.stage.layout.v5'), null)
  assert.equal(storage.getItem('nocturne.stage.layout.v5'), 'original')
})

/** SPEC B.6 / M8ON: a full browser store can interrupt copying before the final marker. */
test('an interrupted storage migration resumes without overwriting a new setting', () => {
  const storage = new BrowserStorage()
  storage.setItem('nocturne.theme.v1', 'old')
  storage.setItem('nocturne.out-loud:project', 'on')
  storage.setItem = function (key, value) {
    if (key === 'osimos.out-loud:project') throw new Error('quota')
    BrowserStorage.prototype.setItem.call(this, key, value)
  }
  assert.throws(() => migrateStorage(storage), /quota/)
  delete storage.setItem
  storage.setItem('osimos.theme.v1', 'chosen')
  migrateStorage(storage)
  assert.equal(storage.getItem('osimos.theme.v1'), 'chosen')
  assert.equal(storage.getItem('osimos.out-loud:project'), 'on')
})

/** SPEC B.6 / M8ON: Injection Console reads the published tab's session storage. */
test('startup migrates the active tab even when local storage already migrated', async () => {
  const localStorage = new BrowserStorage()
  const sessionStorage = new BrowserStorage()
  localStorage.setItem('osimos.storage-migration.v1', '1')
  sessionStorage.setItem('nocturne.injection.thread.project', 'published-thread')
  try {
    globalThis.window = { localStorage, sessionStorage }
    await import('../src/storageMigration.ts?active-tab')
    assert.equal(sessionStorage.getItem('osimos.injection.thread.project'), 'published-thread')
    assert.equal(sessionStorage.getItem('nocturne.injection.thread.project'), 'published-thread')
    assert.equal(localStorage.getItem('osimos.injection.thread.project'), null)
  } finally {
    delete globalThis.window
  }
})
