import assert from 'node:assert/strict'
import test from 'node:test'

import {
  FACTORY_STAGE_LAYOUT,
  STAGE_COLUMNS,
  STAGE_LAYOUT_STORAGE_KEY,
  STAGE_MIN_ZOOM,
  STAGE_ROWS,
  STAGE_UNIT_HEIGHT,
  STAGE_UNIT_WIDTH,
  activeStageLayer,
  addStageModuleInstance,
  cloneFactoryStageLayout,
  createStageLayer,
  fitStageCamera,
  loadStageLayout,
  moduleFitsViewport,
  moduleIsOffscreen,
  moveStageModule,
  openingStageArrangement,
  phoneStageFrame,
  persistStageLayout,
  reframeUntouchedWork,
  recoverStageModule,
  removeStageLayer,
  removeStageModule,
  resizeStageModule,
  restoreStageLayer,
  restoreStageModule,
  selectStageLayer,
  setConversationMode,
  updateStageCamera,
} from '../src/stageLayout.ts'

/** PLAN M2ST1 / P2 requires each layer to retain its own camera and grid-unit module geometry. */
test('layer switching preserves independent camera and module layouts through reload', () => {
  const storage = memoryStorage()
  let layout = moveStageModule(cloneFactoryStageLayout(), 'conversation', 20, 8)
  layout = updateStageCamera(layout, { x: -410, y: 92, zoom: 0.48 })
  layout = selectStageLayer(layout, 'graph')
  layout = updateStageCamera(layout, { x: 75, y: 44, zoom: 1.15 })
  persistStageLayout(storage, layout)

  const restored = loadStageLayout(storage)
  assert.equal(storage.getItem(STAGE_LAYOUT_STORAGE_KEY) !== null, true)
  assert.deepEqual(activeStageLayer(restored).camera, { x: 75, y: 44, zoom: 1.15 })
  const work = restored.layers.find((layer) => layer.layer_id === 'work')
  assert.deepEqual(work?.camera, { x: -410, y: 92, zoom: 0.48 })
  assert.deepEqual(
    work?.modules.find((module) => module.module_id === 'conversation'),
    {
      instance_id: 'conversation', module_id: 'conversation', source_thread_id: undefined,
      conversation_mode: 'focused', x: 20, y: 8, width: 20, height: 20,
    },
  )
})

/** PLAN M2ST1 / P2 requires every module and layer removal to be recoverable without losing its layout. */
test('module and layer removal round-trip exact retained state through the library', () => {
  let layout = removeStageModule(cloneFactoryStageLayout(), 'memory')
  assert.equal(activeStageLayer(layout).modules.some((module) => module.module_id === 'memory'), false)
  assert.ok(activeStageLayer(layout).removed_modules.some((module) => module.module_id === 'memory'))

  layout = restoreStageModule(layout, 'memory')
  assert.deepEqual(
    activeStageLayer(layout).modules.find((module) => module.module_id === 'memory'),
    FACTORY_STAGE_LAYOUT.layers[0].modules.find((module) => module.module_id === 'memory'),
  )

  layout = removeStageLayer(layout, 'work')
  assert.equal(layout.layers.some((layer) => layer.layer_id === 'work'), false)
  assert.equal(layout.removed_layers.some((layer) => layer.layer_id === 'work'), true)
  layout = restoreStageLayer(layout, 'work')
  assert.equal(layout.active_layer_id, 'work')
  assert.deepEqual(activeStageLayer(layout), FACTORY_STAGE_LAYOUT.layers[0])
})

/** PLAN M2ST1 / P2 requires zoom-out overview and an exact recall signal for off-screen modules. */
test('whole-stage fit and off-screen classification use the same camera geometry', () => {
  const module = FACTORY_STAGE_LAYOUT.layers[0].modules[2]
  assert.equal(moduleIsOffscreen(module, { x: -2000, y: 0, zoom: 1 }, 1280, 720), true)

  const fitted = fitStageCamera(1280, 720)
  assert.ok(fitted.zoom >= STAGE_MIN_ZOOM)
  assert.equal(moduleIsOffscreen(module, fitted, 1280, 720), false)
})

/** F055, SD-133 and M8LP: every Library frame fits a phone at native scale without moving the saved module's centre. */
test('every phone frame fits the viewport and the camera recalls its centre', () => {
  const factory = cloneFactoryStageLayout()
  const modules = factory.layers.flatMap(layer => [...layer.modules, ...layer.removed_modules].map(module => ({ module, layer })))
  for (const width of [320, 390, 480]) {
    for (const { module, layer } of modules) {
      let layout = selectStageLayer(cloneFactoryStageLayout(), layer.layer_id)
      layout = restoreStageModule(layout, module.module_id)
      layout = updateStageCamera(layout, { x: -4000, y: -4000, zoom: .8 })
      const recovered = activeStageLayer(recoverStageModule(layout, module.instance_id, width, 700))
      const saved = recovered.modules.find(item => item.instance_id === module.instance_id)
      const { camera } = recovered
      const frame = phoneStageFrame(saved, width, 700, camera.zoom)
      assert.ok(frame.width * STAGE_UNIT_WIDTH <= width, module.module_id)
      assert.ok(frame.height * STAGE_UNIT_HEIGHT < 700, module.module_id)
      assert.ok(Math.abs(camera.x + (frame.x + frame.width / 2) * STAGE_UNIT_WIDTH * camera.zoom - width / 2) <= .5)
      assert.ok(Math.abs(camera.y + (frame.y + frame.height / 2) * STAGE_UNIT_HEIGHT * camera.zoom - 350) <= .5)
    }
  }
})

/** F055, M3OM, and B.6 r8 require one phone recovery action for Recipe and the Conversation stack. */
test('off-screen recovery fits Recipe and Conversation stack at native scale inside 390 by 844', () => {
  const viewportWidth = 390
  const viewportHeight = 749

  let recipeLayout = selectStageLayer(cloneFactoryStageLayout(), 'graph')
  recipeLayout = restoreStageModule(recipeLayout, 'recipe')
  recipeLayout = updateStageCamera(recipeLayout, { x: -5000, y: -5000, zoom: 0.86 })
  recipeLayout = recoverStageModule(recipeLayout, 'recipe', viewportWidth, viewportHeight)
  const recipeLayer = activeStageLayer(recipeLayout)
  const recipe = recipeLayer.modules.find((module) => module.module_id === 'recipe')
  assert.deepEqual(recipe, { instance_id: 'recipe', module_id: 'recipe', x: 124, y: 70, width: 7, height: 20 })
  assert.equal(recipeLayer.camera.zoom, 1)
  assert.equal(moduleFitsViewport(
    recipe, recipeLayer.camera, viewportWidth, viewportHeight, 12,
  ), true)
  assert.equal(moduleIsOffscreen(
    recipe, recipeLayer.camera, viewportWidth, viewportHeight,
  ), false)

  let deckLayout = updateStageCamera(
    setConversationMode(cloneFactoryStageLayout(), 'conversation', 'stack'),
    { x: -5000, y: -5000, zoom: 0.64 },
  )
  deckLayout = recoverStageModule(deckLayout, 'conversation', viewportWidth, viewportHeight)
  const deckLayer = activeStageLayer(deckLayout)
  const deck = deckLayer.modules.find((module) => module.module_id === 'conversation')
  assert.deepEqual(deck, {
    instance_id: 'conversation', module_id: 'conversation',
    conversation_mode: 'stack', x: 106, y: 68, width: 7, height: 20,
  })
  assert.equal(deckLayer.camera.zoom, 1)
  assert.equal(moduleFitsViewport(
    deck, deckLayer.camera, viewportWidth, viewportHeight, 12,
  ), true)
})

/** F055 keeps ordinary desktop recovery geometry intact when the complete module already fits. */
test('off-screen recovery preserves module size when centered geometry fits', () => {
  let layout = selectStageLayer(cloneFactoryStageLayout(), 'graph')
  layout = restoreStageModule(layout, 'recipe')
  const before = activeStageLayer(layout).modules.find((module) => module.module_id === 'recipe')
  layout = updateStageCamera(layout, { x: -5000, y: -5000, zoom: 0.86 })
  layout = recoverStageModule(layout, 'recipe', 1440, 900)
  const layer = activeStageLayer(layout)
  const recovered = layer.modules.find((module) => module.module_id === 'recipe')

  assert.deepEqual(recovered, before)
  assert.equal(moduleFitsViewport(recovered, layer.camera, 1440, 900, 12), true)
})

/** PLAN M2ST1 / P2 keeps factory Graph and Injection ordinary removable Stage modules. */
test('factory layers contain Graph and Injection as stage modules, never fixed tabs', () => {
  const graph = FACTORY_STAGE_LAYOUT.layers.find((layer) => layer.layer_id === 'graph')
  const injection = FACTORY_STAGE_LAYOUT.layers.find((layer) => layer.layer_id === 'injection')

  assert.deepEqual(graph?.modules.map((module) => module.module_id), ['memory_graph'])
  assert.deepEqual(graph?.removed_modules.map((module) => module.module_id), ['palace_nebula', 'farm', 'roots'])
  assert.deepEqual(injection?.modules.map((module) => module.module_id), ['injection_console'])
})

/** ADR-018 / FL-123: adding an opt-in 3D module on another layer must survive reload. */
test('three visualization modules move from the library without duplicate stored identities', () => {
  let layout = createStageLayer(cloneFactoryStageLayout())
  for (const id of ['farm', 'roots', 'palace_nebula']) layout = restoreStageModule(layout, id)
  const storage = memoryStorage()
  persistStageLayout(storage, layout)
  const restored = loadStageLayout(storage)
  assert.equal(restored.active_layer_id, layout.active_layer_id)
  assert.deepEqual(activeStageLayer(restored).modules.map(m => m.module_id), ['palace_nebula', 'farm', 'roots'])
  const instances = restored.layers.flatMap(l => [...l.modules, ...l.removed_modules]).map(m => m.instance_id)
  assert.equal(new Set(instances).size, instances.length)
})

/** P2.4 makes Palace State a small ordinary Stage module, including removal and restore. */
test('Palace State is mounted beside Spend and survives the shared library lifecycle', () => {
  const factory = FACTORY_STAGE_LAYOUT.layers.find((layer) => layer.layer_id === 'work')
  assert.deepEqual(
    factory?.modules.filter((module) => ['vitals', 'palace_state'].includes(module.module_id)).map((module) => module.module_id),
    ['vitals', 'palace_state'],
  )

  const removed = removeStageModule(cloneFactoryStageLayout(), 'palace_state')
  assert.equal(activeStageLayer(removed).modules.some((module) => module.module_id === 'palace_state'), false)
  const restored = restoreStageModule(removed, 'palace_state')
  assert.deepEqual(
    activeStageLayer(restored).modules.find((module) => module.module_id === 'palace_state'),
    factory?.modules.find((module) => module.module_id === 'palace_state'),
  )
})

/** PLAN M3GE / P2 keeps the opt-in engine spike recoverable with one migration. */
test('Palace Nebula begins in the Graph library and migrates existing layouts once', () => {
  const factoryGraph = FACTORY_STAGE_LAYOUT.layers.find((layer) => layer.layer_id === 'graph')
  assert.deepEqual(factoryGraph?.removed_modules.map((module) => module.module_id), ['palace_nebula', 'farm', 'roots'])

  const storage = memoryStorage()
  const legacyV3 = cloneFactoryStageLayout()
  legacyV3.layers = legacyV3.layers.map((layer) => ({
    ...layer,
    modules: layer.modules.filter((module) => module.module_id !== 'palace_nebula'),
    removed_modules: layer.removed_modules.filter((module) => module.module_id !== 'palace_nebula'),
  }))
  storage.setItem(STAGE_LAYOUT_STORAGE_KEY, JSON.stringify(legacyV3))

  const migrated = loadStageLayout(storage)
  const graph = migrated.layers.find((layer) => layer.layer_id === 'graph')
  assert.equal(graph?.removed_modules.filter((module) => module.module_id === 'palace_nebula').length, 1)
  const restored = restoreStageModule(selectStageLayer(migrated, 'graph'), 'palace_nebula')
  assert.equal(activeStageLayer(restored).modules.some((module) => module.module_id === 'palace_nebula'), true)
})

/** PLAN M2MI/P1.5 moves corpus ingestion off the header and onto the ordinary recoverable Stage. */
test('Memory Ingest is a factory Stage module and joins an existing v3 layout once', () => {
  const factoryWork = FACTORY_STAGE_LAYOUT.layers.find((layer) => layer.layer_id === 'work')
  assert.equal(factoryWork?.modules.some((module) => module.module_id === 'palace_queue'), true)

  const storage = memoryStorage()
  const legacyV3 = cloneFactoryStageLayout()
  legacyV3.layers = legacyV3.layers.map((layer) => ({
    ...layer,
    modules: layer.modules.filter((module) => module.module_id !== 'palace_queue'),
    removed_modules: layer.removed_modules.filter((module) => module.module_id !== 'palace_queue'),
  }))
  storage.setItem(STAGE_LAYOUT_STORAGE_KEY, JSON.stringify(legacyV3))

  const migrated = loadStageLayout(storage)
  const work = migrated.layers.find((layer) => layer.layer_id === 'work')
  assert.equal(work?.modules.filter((module) => module.module_id === 'palace_queue').length, 1)

  const removed = removeStageModule(migrated, 'palace_queue')
  persistStageLayout(storage, removed)
  const reloaded = loadStageLayout(storage)
  assert.equal(activeStageLayer(reloaded).modules.some((module) => module.module_id === 'palace_queue'), false)
  assert.equal(activeStageLayer(reloaded).removed_modules.some((module) => module.module_id === 'palace_queue'), true)
})

/** SYM12 / P2.3 keeps Recipe owner-additive, removable, and exactly restorable. */
test('Recipe joins the chosen layer from Library and round-trips its placement', () => {
  const graphLayout = selectStageLayer(cloneFactoryStageLayout(), 'graph')
  const added = restoreStageModule(graphLayout, 'recipe')
  assert.deepEqual(activeStageLayer(added).modules.at(-1), {
    instance_id: 'recipe', module_id: 'recipe', x: 124, y: 70, width: 24, height: 20,
  })

  const removed = removeStageModule(added, 'recipe')
  assert.equal(activeStageLayer(removed).modules.some((module) => module.module_id === 'recipe'), false)
  const restored = restoreStageModule(removed, 'recipe')
  assert.deepEqual(activeStageLayer(restored).modules.at(-1), {
    instance_id: 'recipe', module_id: 'recipe', x: 124, y: 70, width: 24, height: 20,
  })
})

/** PLAN M2TC / P2 removes per-module size caps: only the finite Stage grid limits huge and tiny resizing. */
test('Spend can shrink to one cell and grow to the complete Stage grid', () => {
  const tiny = resizeStageModule(cloneFactoryStageLayout(), 'vitals', -20, 0, 'nw')
  assert.deepEqual(
    activeStageLayer(tiny).modules.find((module) => module.module_id === 'vitals'),
    { instance_id: 'vitals', module_id: 'vitals', x: 121, y: 97, width: 1, height: 1 },
  )

  const huge = resizeStageModule(cloneFactoryStageLayout(), 'vitals', 1000, 1000, 'nw')
  assert.deepEqual(
    activeStageLayer(huge).modules.find((module) => module.module_id === 'vitals'),
    { instance_id: 'vitals', module_id: 'vitals', x: 0, y: 0, width: STAGE_COLUMNS, height: STAGE_ROWS },
  )
})

/** SPEC D.2 138-139 and M3OM: sources and consumers retain independent instance identity. */
test('Conversation, Context Bars, Spend, and Graph can each add independent Stage instances', () => {
  const storage = memoryStorage()
  let layout = cloneFactoryStageLayout()
  for (const moduleId of ['conversation', 'context_bars', 'vitals', 'memory_graph']) {
    layout = addStageModuleInstance(layout, moduleId)
  }
  persistStageLayout(storage, layout)

  const restored = loadStageLayout(storage)
  const instances = restored.layers.flatMap((layer) => layer.modules.map((module) => module.instance_id))
  assert.ok(instances.includes('conversation:2'))
  assert.ok(instances.includes('context_bars:2'))
  assert.ok(instances.includes('vitals:2'))
  assert.ok(instances.includes('memory_graph:2'))
  assert.equal(new Set(instances).size, instances.length)
})

/** PLAN M2SP / P2 requires a new layer to be one obvious click and immediately usable. */
test('create layer appends one active empty tab without disturbing existing layers', () => {
  const original = cloneFactoryStageLayout()
  const created = createStageLayer(original)

  assert.equal(created.layers.length, original.layers.length + 1)
  assert.equal(created.active_layer_id, 'layer-1')
  assert.deepEqual(activeStageLayer(created), {
    layer_id: 'layer-1',
    name: 'Layer 1',
    camera: original.layers[0].camera,
    modules: [],
    removed_modules: [],
  })
  assert.deepEqual(original, FACTORY_STAGE_LAYOUT)
})

/** PLAN M3OM / P2: v4 Chat and Deck instances migrate in place into one module with durable postures. */
test('v4 Chat and Deck layouts migrate cleanly into focused and stack Conversation instances', () => {
  const storage = memoryStorage()
  storage.setItem('nocturne.stage.layout.v4', JSON.stringify({
    version: 4,
    active_layer_id: 'work',
    scopes: { chat: 'ATTUNED', deck: 'GLOBAL' },
    layers: [{
      layer_id: 'work',
      name: 'Work',
      camera: { x: 12, y: 18, zoom: 0.75 },
      modules: [
        { instance_id: 'chat', module_id: 'chat', source_thread_id: 'thread-a', x: 8, y: 9, width: 20, height: 20 },
        { instance_id: 'deck', module_id: 'deck', x: 42, y: 11, width: 16, height: 20 },
      ],
      removed_modules: [],
    }],
    removed_layers: [],
  }))

  const migrated = loadStageLayout(storage)
  assert.equal(migrated.version, 5)
  assert.deepEqual(activeStageLayer(migrated).modules, [
    {
      instance_id: 'conversation', module_id: 'conversation', source_thread_id: 'thread-a',
      conversation_mode: 'focused', x: 8, y: 9, width: 20, height: 20,
    },
    {
      instance_id: 'conversation:2', module_id: 'conversation', source_thread_id: undefined,
      conversation_mode: 'stack', x: 42, y: 11, width: 16, height: 20,
    },
    FACTORY_STAGE_LAYOUT.layers[0].modules.find((module) => module.module_id === 't3'),
    FACTORY_STAGE_LAYOUT.layers[0].modules.find((module) => module.module_id === 'palace_queue'),
  ])
  assert.equal(migrated.scopes.conversation, 'ATTUNED')
  assert.equal(migrated.scopes['conversation:2'], 'GLOBAL')
})

/** P2.5 / SD-114 (M8TD): an arranged layout keeps its places when T3 joins it, and loads again. */
test('T3 joins an arranged layout beside its modules and the stored layout loads again', () => {
  const storage = memoryStorage()
  const t3 = FACTORY_STAGE_LAYOUT.layers[0].modules.find((module) => module.module_id === 't3')
  const arranged = cloneFactoryStageLayout()
  arranged.layers[0].modules = arranged.layers[0].modules
    .filter((module) => module.module_id !== 't3')
    .map((module) => module.module_id === 'memory' ? { ...module, x: t3.x, y: t3.y } : module)
  storage.setItem(STAGE_LAYOUT_STORAGE_KEY, JSON.stringify(arranged))

  const joined = loadStageLayout(storage)
  const placed = joined.layers[0].modules
  const memory = placed.find((module) => module.module_id === 'memory')
  const added = placed.find((module) => module.module_id === 't3')
  assert.deepEqual([memory.x, memory.y], [t3.x, t3.y])
  assert.ok(added.x >= Math.max(...placed.filter((module) => module !== added).map((module) => module.x + module.width)))

  persistStageLayout(storage, moveStageModule(joined, 'conversation', 20, 8))
  const again = loadStageLayout(storage).layers[0].modules
  const kept = again.find((module) => module.module_id === 't3')
  assert.deepEqual([kept.x, kept.y, kept.width, kept.height], [added.x, added.y, added.width, added.height])
  assert.equal(again.find((module) => module.module_id === 'conversation').x, 20)
})

/** PLAN M2SP / P2 enlarges and recenters the Stage without moving an owner's saved v2 layout on screen. */
test('v2 layouts migrate into the centered fine coordinate space with screen geometry preserved', () => {
  const storage = memoryStorage()
  storage.setItem('nocturne.stage.layout.v2', JSON.stringify({
    version: 2,
    active_layer_id: 'work',
    scopes: {},
    layers: [{
      layer_id: 'work',
      name: 'Work',
      camera: { x: 36, y: 30, zoom: 0.64 },
      modules: [{ module_id: 'chat', x: 5, y: 1, width: 10, height: 10 }],
      removed_modules: [],
    }],
    removed_layers: [],
  }))

  const migrated = loadStageLayout(storage)
  const conversation = activeStageLayer(migrated).modules[0]
  assert.equal(migrated.version, 5)
  assert.equal(conversation.module_id, 'conversation')
  assert.equal(conversation.conversation_mode, 'focused')
  assert.ok(conversation.x > STAGE_COLUMNS / 3)
  assert.ok(conversation.y > STAGE_ROWS / 3)
  assert.equal(conversation.width * STAGE_UNIT_WIDTH, 10 * 96)
  assert.equal(conversation.height * STAGE_UNIT_HEIGHT, 10 * 72)
  assert.ok(Math.abs(
    migrated.layers[0].camera.x + conversation.x * STAGE_UNIT_WIDTH * 0.64 -
    (36 + 5 * 96 * 0.64)
  ) < 1)
  assert.ok(Math.abs(
    migrated.layers[0].camera.y + conversation.y * STAGE_UNIT_HEIGHT * 0.64 -
    (30 + 1 * 72 * 0.64)
  ) < 1)
})

function memoryStorage() {
  const values = new Map()
  return {
    getItem(key) {
      return values.get(key) ?? null
    },
    setItem(key, value) {
      values.set(key, value)
    },
  }
}

/** M3EX-27 / P2.5: the Stage opens readable (full size) and remembers Sheet or Stage across a reload. */
test('the factory Work layer opens at full size and the view mode persists', async () => {
  assert.equal(activeStageLayer(cloneFactoryStageLayout()).camera.zoom, 1)
  const { readFile } = await import('node:fs/promises')
  const app = await readFile(new URL('../src/App.tsx', import.meta.url), 'utf8')
  assert.match(app, /useState\(initialSheetMode\)/u)
  assert.match(app, /localStorage\.setItem\(SHEET_MODE_STORAGE_KEY, String\(sheetMode\)\)/u)
})

/** M3EX-28 / P2.5: "Whole stage" frames the layer's modules, not the empty canvas, and a
 * module added from the Library never lands on top of one already there.
 */
test('whole stage fits the modules and library adds land clear of others', () => {
  const layer = activeStageLayer(cloneFactoryStageLayout())
  const fitted = fitStageCamera(1440, 900, layer.modules)
  assert.ok(fitted.zoom > 0.3, `fit zoom ${fitted.zoom}`)
  for (const module of layer.modules) {
    assert.ok(fitted.x + module.x * STAGE_UNIT_WIDTH * fitted.zoom >= 0)
    assert.ok(fitted.x + (module.x + module.width) * STAGE_UNIT_WIDTH * fitted.zoom <= 1440)
    assert.ok(fitted.y + (module.y + module.height) * STAGE_UNIT_HEIGHT * fitted.zoom <= 900)
  }
  assert.ok(fitStageCamera(1440, 900).zoom < 0.2)

  const overlaps = (a, b) => a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height
  for (const add of [
    (layout) => restoreStageModule(layout, 'jobs'),
    (layout) => addStageModuleInstance(layout, 'conversation', null),
  ]) {
    const modules = activeStageLayer(add(cloneFactoryStageLayout())).modules
    for (const [index, module] of modules.entries()) {
      for (const other of modules.slice(index + 1)) {
        assert.ok(!overlaps(module, other), `${module.instance_id} overlaps ${other.instance_id}`)
      }
    }
  }
})

/** PLAN M8LQ / P2.5: the right and bottom edges can be full while another region is free. */
test('restoring desk instruments on a crowded Stage keeps their frames clear', () => {
  let layout = cloneFactoryStageLayout()
  for (const id of ['jobs', 'security', 'profiler', 'farm', 'roots', 'recipe', 'injection_console']) {
    const previous = activeStageLayer(layout).modules
    layout = restoreStageModule(layout, id)
    const modules = activeStageLayer(layout).modules
    assert.deepEqual(modules.filter(module => module.instance_id !== id), previous)
    const added = modules.find(module => module.instance_id === id)
    for (const other of modules.filter(module => module !== added)) {
      assert.ok(added.x + added.width <= other.x || other.x + other.width <= added.x ||
        added.y + added.height <= other.y || other.y + other.height <= added.y, id + ' overlaps ' + other.instance_id)
    }
  }
})

/** P2.5 / A-104 (SD-124): a fresh Stage opens on Threads, T3 and Memory, whole and at
 * 100%, with no empty band above; Nocturne's own Conversation is out of the window, one tap away.
 * A phone-width window opens filled by T3 alone, never under 100%. */
test('a fresh work layer opens on Threads, T3 and Memory, fitted to the window', () => {
  const factory = activeStageLayer(cloneFactoryStageLayout()).modules
  const screen = (camera, module) => ({
    left: camera.x + module.x * STAGE_UNIT_WIDTH * camera.zoom,
    right: camera.x + (module.x + module.width) * STAGE_UNIT_WIDTH * camera.zoom,
    top: camera.y + module.y * STAGE_UNIT_HEIGHT * camera.zoom,
    bottom: camera.y + (module.y + module.height) * STAGE_UNIT_HEIGHT * camera.zoom,
  })
  const overlaps = (a, b) => a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height
  for (const [width, height] of [
    [1267, 780], [1440, 800], [1920, 950], [1024, 700], [768, 774],
    [390, 700], [390, 686], [360, 640], [414, 780], [430, 760],
  ]) {
    const { modules, camera } = openingStageArrangement(width, height, factory)
    const box = (id) => screen(camera, modules.find((module) => module.instance_id === id))
    // At his laptop window and wider the three stand together; narrower, T3 is not squeezed for them.
    const shown = width < 1267 ? ['t3'] : ['threads', 't3', 'memory']
    assert.ok(box('t3').right - box('t3').left >= Math.min(480, width - 27), `${width}: T3 keeps a usable width`)
    assert.ok(camera.zoom >= 1, `${width}: zoom ${camera.zoom}`)
    for (const id of shown) {
      const at = box(id)
      assert.ok(at.left >= 0 && at.right <= width, `${width}: ${id} whole across`)
      assert.ok(Math.abs(at.top - 24) <= 1, `${width}: ${id} starts under the toolbar, no empty band`)
      assert.ok(at.bottom <= height - 56, `${width}: ${id} clear of the Off-screen bar`)
    }
    for (const module of modules.filter((item) => !shown.includes(item.instance_id))) {
      const at = screen(camera, module)
      assert.ok(at.left >= width || at.right <= 0 || at.top >= height, `${width}: ${module.instance_id} out of the window`)
    }
    if (shown.length === 3) assert.ok(box('threads').right <= box('t3').left && box('t3').right <= box('memory').left)
    else if (width < 600) {
      // A trip along the Off-screen bar brings T3 back at the size it opened, clear of the bar.
      let layout = cloneFactoryStageLayout()
      layout = updateStageCamera({ ...layout, layers: layout.layers.map((layer, index) => index === 0 ? { ...layer, modules } : layer) }, camera)
      for (const id of ['threads', 'conversation', 'memory', 't3']) layout = recoverStageModule(layout, id, width, height)
      const back = activeStageLayer(layout)
      const t3 = back.modules.find((module) => module.instance_id === 't3')
      assert.deepEqual([t3.width, t3.height, back.camera.zoom], [modules.find((module) => module.instance_id === 't3').width, modules.find((module) => module.instance_id === 't3').height, camera.zoom])
      const at = screen(back.camera, t3)
      assert.ok(at.left >= 0 && at.right <= width && at.top >= 0 && at.bottom <= height - 48, `${width}: T3 whole after the trip`)
    }
    for (const [index, module] of modules.entries()) {
      for (const other of modules.slice(index + 1)) {
        assert.ok(!overlaps(module, other), `${width}: ${module.instance_id} overlaps ${other.instance_id}`)
      }
    }
  }
})

/** P2.5 / A-104 (M3W5B-33): the Work layer is arranged for the window until the owner makes it
 * his own; a camera he moved or a module he moved, resized, added or removed is kept. */
test('an untouched work layer follows the window; an arranged one is kept', () => {
  const storage = memoryStorage()
  const framed = reframeUntouchedWork(cloneFactoryStageLayout(), 1440, 800, storage)
  assert.notDeepEqual(activeStageLayer(framed), activeStageLayer(cloneFactoryStageLayout()))
  const reframed = reframeUntouchedWork(framed, 1200, 700, storage)
  assert.notDeepEqual(activeStageLayer(reframed), activeStageLayer(framed))
  assert.equal(reframeUntouchedWork(reframed, 1200, 700, storage), reframed)
  const panned = updateStageCamera(reframed, { ...activeStageLayer(reframed).camera, x: 10 })
  assert.equal(reframeUntouchedWork(panned, 800, 500, storage), panned)
  for (const arrange of [
    (layout) => moveStageModule(layout, 'memory', activeStageLayer(layout).modules[2].x + 1, activeStageLayer(layout).modules[2].y),
    (layout) => removeStageModule(layout, 'memory'),
    (layout) => addStageModuleInstance(layout, 'conversation', null),
  ]) {
    for (const start of [cloneFactoryStageLayout(), reframed]) {
      const arranged = arrange(start)
      assert.equal(reframeUntouchedWork(arranged, 800, 500, storage), arranged)
    }
  }
})
