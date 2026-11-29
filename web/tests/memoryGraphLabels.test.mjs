import assert from 'node:assert/strict'
import test from 'node:test'

import { declutterGraphLabels } from '../src/memoryGraphLabels.ts'

/** PLAN M2ST3 finding 7a and SPEC P2.3 require graph labels to declare priority and never collide. */
test('keeps the highest-signal label when graph labels collide', () => {
  const labels = declutterGraphLabels([
    candidate('ordinary', 'An ordinary long memory label', 40, { injections: 9 }),
    candidate('current', 'Current context memory label', 45, { current: true }),
    candidate('selected', 'Selected memory label', 50, { selected: true }),
  ])

  // TASTE-06: the winner keeps the place below its node, the next tries above, the third hides.
  assert.deepEqual(labels.map((label) => label.id), ['current', 'selected'])
  const selected = labels.find((label) => label.id === 'selected')
  assert.equal(selected.text, 'Selected memory…')
  assert.ok(selected.priority >= 10_000)
  assert.ok(selected.y > 18 && labels.find((label) => label.id === 'current').y < 18)
  assert.equal(overlap(labels[0].box, labels[1].box), false)
})

/** SPEC P2.3 (TASTE-06): neighbors in the graph's grid all keep their names; none overlap. */
test('a row of grid neighbors is labelled above and below instead of hidden', () => {
  const row = [0, 1, 2, 3, 4].map((index) => candidate(`n${index}`, `Neighbor memory number ${index}`, 14 + index * 18))
  const labels = declutterGraphLabels(row)
  assert.equal(labels.length, 5)
  for (let index = 0; index < labels.length; index += 1) {
    for (let other = index + 1; other < labels.length; other += 1) {
      assert.equal(overlap(labels[index].box, labels[other].box), false)
    }
  }
})

/** SPEC P2.3 and PLAN M2ST3 require the declutter result itself to be mechanically non-overlapping. */
test('retains separated labels with non-overlapping boxes inside the graph viewbox', () => {
  const labels = declutterGraphLabels([
    candidate('left', 'Left memory', 8),
    candidate('middle', 'Middle memory', 50),
    candidate('right', 'Right memory', 96),
  ])

  assert.equal(labels.length, 3)
  for (const label of labels) {
    assert.ok(label.box.left >= 0)
    assert.ok(label.box.right <= 100)
  }
  for (let index = 0; index < labels.length; index += 1) {
    for (let other = index + 1; other < labels.length; other += 1) {
      assert.equal(overlap(labels[index].box, labels[other].box), false)
    }
  }
})

/** SPEC P2.3 and SD-133: enlarged labels in a populated phone graph must not overlap. */
test('reserves the rendered phone font size across several rows of memories', () => {
  const nodes = Array.from({ length: 12 }, (_, i) =>
    candidate(String(i), 'Cycle shop memory', 14 + (i % 4) * 18, { y: 18 + Math.floor(i / 4) * 25 }))
  const fontSize = 4
  const labels = declutterGraphLabels(nodes, { width: 82, height: 93, fontSize })
  assert.ok(labels.length >= 2)
  for (const [i, label] of labels.entries()) {
    const { box } = label
    assert.ok(box.right - box.left >= label.text.length * fontSize * .65)
    assert.ok(box.bottom - box.top >= fontSize)
    assert.ok(box.left >= 0 && box.right <= 82)
    assert.ok(labels.slice(i + 1).every(other => !overlap(box, other.box)))
  }
})

function candidate(id, label, x, overrides = {}) {
  return {
    id, label, x, y: 18, radius: 3,
    selected: false, current: false, pinned: false, injections: 0,
    ...overrides,
  }
}

function overlap(left, right) {
  return !(
    left.right <= right.left || right.right <= left.left ||
    left.bottom <= right.top || right.bottom <= left.top
  )
}
