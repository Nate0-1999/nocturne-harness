import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

/** SPEC B.6 r14 / H7: execute the real socket class at its two refusal boundaries. */
test('snapshot and connection walls quote their actual error messages', () => {
  const source = readFileSync(new URL('../src/socket.ts', import.meta.url), 'utf8')
  const state = { selectedThreadId: 'thread', threads: { thread: { awaitingSnapshot: true } } }
  const exports = {}
  const javascript = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText
  vm.runInNewContext(javascript, {
    exports,
    WebSocket: { OPEN: 1 },
    require: (name) => name === './store' ? { useHarnessStore: { getState: () => state } } : {},
  })
  const client = new exports.HarnessSocketClient()
  assert.throws(() => client.submitPrompt('hello'), {
    message: 'wait for the authoritative thread snapshot before submitting',
  })
  state.threads.thread.awaitingSnapshot = false
  assert.throws(() => client.submitPrompt('hello'), { message: 'Harness is not connected' })
})

/** ADR-018 / SPEC B.6 r14: a remote module never accepts an external host origin. */
test('module host wall rejects external origins and accepts a local port', () => {
  const text = readFileSync(new URL('../src/rackBridge.tsx', import.meta.url), 'utf8')
  const source = ts.createSourceFile('rackBridge.tsx', text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  const functionNode = source.statements.find(node => ts.isFunctionDeclaration(node) && node.name.text === 'remoteHostOrigin')
  const javascript = ts.transpileModule(functionNode.getText(source), {}).outputText
  const context = vm.createContext({ URL, location: { href: 'http://localhost:4000/?rack_host=https://outside.example' } })
  vm.runInContext(javascript, context)
  assert.throws(() => context.remoteHostOrigin(), {
    message: 'rack frame did not receive a valid local host origin',
  })
  context.location.href = 'http://localhost:4000/?rack_host=http://127.0.0.1:4000'
  assert.equal(context.remoteHostOrigin(), 'http://127.0.0.1:4000')
  context.location.href = 'https://phone.test/private-rack.html?rack_host=https://phone.test'
  assert.equal(context.remoteHostOrigin(), 'https://phone.test')
  context.location.href = 'https://phone.test/private-rack.html?rack_host=https://another.test'
  assert.throws(() => context.remoteHostOrigin(), {
    message: 'rack frame did not receive its private host origin',
  })
})

/** SPEC C.4 / F158 (FL-173): the Palace banner clears on recovery, not only when the one
 * request that failed is repeated.
 */
test('a stale Palace availability banner clears when any later request succeeds', () => {
  const store = readFileSync(new URL('../src/store.ts', import.meta.url), 'utf8')
  assert.match(store, /current\?\.source === source \|\| current\?\.message\.startsWith\('The Palace is '\)/u)
})

/** F165: a refused /remember emptied the composer and lost the fact; the text this composer
 * sent comes back to an empty composer once its answer is marked refused. */
test('a refused /remember hands its text back to an empty composer', () => {
  const app = readFileSync(new URL('../src/App.tsx', import.meta.url), 'utf8')
  const effect = app.slice(app.indexOf('const sentRememberRef = useRef'), app.indexOf('function archiveThread()'))

  assert.ok(app.includes(String.raw`sentRememberRef.current = /^\/remember(?:\s|$)/u.test(prompt) ? prompt : null`))
  assert.match(effect, /event\.event_kind === 'remember_refused'/u)
  assert.match(effect, /draft\.trim\(\) !== ''/u)
  assert.match(effect, /setDraft\(sent\)/u)
  assert.match(effect, /type: 'draft\.update', thread_id: selectedThreadId, draft: sent/u)
})

/** A-019 / F158 (FL-018): with the Palace down, the run's later spend notice replaced "Memory is
 * unavailable", so the answer finished with no word that the memory check was skipped. */
test('a later notice of the same run keeps the memory-unavailable sentence', () => {
  const store = readFileSync(new URL('../src/store.ts', import.meta.url), 'utf8')
  const start = store.indexOf('function keepMemoryNotice(')
  const source = store.slice(start, store.indexOf('\nfunction replaceThread(', start))
  const js = ts.transpileModule(`${source}\nresult = keepMemoryNotice`, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  const context = { result: null }
  vm.runInNewContext(js, context)
  const keep = context.result
  const memory = { message: 'Memory is unavailable; continuing without injected context.', detail: { code: 'memory_unavailable', run_id: 'r1' } }
  const spend = { message: 'Answer delivered; 6 spend receipt line(s) are waiting for the ledger.', detail: { code: 'spend_pending', run_id: 'r1' } }

  assert.equal(keep(memory, spend).message, `${memory.message} ${spend.message}`)
  assert.equal(keep(memory, spend).detail, spend.detail)
  assert.equal(keep(memory, { ...spend, detail: { code: 'spend_pending', run_id: 'r2' } }).message, spend.message)
  assert.equal(keep(null, spend), spend)
})
