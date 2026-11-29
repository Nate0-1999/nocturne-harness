import assert from 'node:assert/strict'
import test from 'node:test'
import { failureMessage, responseFailure, serverMessage } from '../src/requestFailure.ts'

/** A-112 / ADR-023: a rejected selection and a running answer need different next steps. */
test('model settings show the recovery for the actual refusal', async t => {
  for (const [status, detail] of [
    [422, 'The tool did not report a context size for this model. Choose another model.'],
    [422, 'This model is unavailable here. Choose another model.'],
    [409, 'Wait for the answer to finish.'],
  ]) await t.test(detail, async () => {
    const error = await responseFailure(new Response(JSON.stringify({ detail }), { status }))
    assert.equal(failureMessage(error, 'The model setting was not saved. Try the change again.'), detail)
  })
})

/** P4 / SD-096 rule (e): a broken network response cannot expose diagnostics. */
test('request failures hide exceptions, status text and structured diagnostics', async () => {
  const next = 'The document could not be read. Keep the file and upload it again.'
  for (const detail of ['Rack action failed (503)', { code: 'internal_error' },
    'RuntimeError: database password rejected.', 'An unexpected database secret was exposed.']) {
    const error = await responseFailure(new Response(JSON.stringify({ detail }), { status: 503 }))
    assert.equal(failureMessage(error, next), next)
  }
  assert.equal(failureMessage(new TypeError('Failed to fetch'), next), next)
  assert.equal(failureMessage(new SyntaxError('Unexpected token in JSON'), next), next)
})

/** F219/M8LC: already-authored guidance survives the request boundary verbatim. */
test('an authored refusal and its next step stay as written', async () => {
  const sentence = 'Nothing changed. Edit the memory body before saving.'
  const error = await responseFailure(new Response(JSON.stringify({ detail: sentence }), { status: 409 }))
  assert.equal(failureMessage(error, 'The edit was not saved. Try again.'), sentence)
  assert.equal(serverMessage('The Palace is still busy. Try again shortly.', 'Try again.'),
    'The Palace is still busy. Try again shortly.')
})

/** SPEC C.6 / FL-018 / F230: a spend warning must not erase the memory-degraded notice,
 * whichever reason it gives; F241: the last Symphony refusal stays as written. */
test('the local-copy clock and a joined authored notice retain their wording', () => {
  const spend = 'Answer delivered; 2 spend receipt line(s) are waiting for the ledger (durably on disk).'
  for (const sentence of [
    'The Palace is unreachable; memory is from the local copy, as of 18:30. The Palace is still busy. Try again shortly.',
    `The Palace is unreachable; memory is from the local copy, as of 18:30. ${spend}`,
    `The Palace did not answer in time; memory is from the local copy, as of 18:30. ${spend}`,
    'Memory is from the local copy, as of Nov 17, 18:30.',
    'This attempt has already returned; the judges are reviewing it.',
  ]) assert.equal(serverMessage(sentence, 'The request failed. Try again.'), sentence)
})
