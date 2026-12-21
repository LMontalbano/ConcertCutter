import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'

globalThis.document = { querySelector: () => null }
let timers
globalThis.window = {
  clearTimeout: id => timers.delete(id),
  setTimeout: fn => { timers.add(fn); return fn },
}
const { api } = await import('../src/lib/api.ts')
const { session } = await import('../src/lib/session.svelte.ts')
let state, player

beforeEach(() => {
  timers = new Set()
  state = {
    source: 'A.wav', audioId: 1, duration: 10, saved: '', saveState: 'idle',
    hasLevels: true, tracks: [], segments: [{ index: 0, start: 1, end: 9, kind: 'music' }],
  }
  api.state = async () => ({ ...state })
  api.envelope = async () => ({ data: new Float32Array([1]), headers: new Headers() })
  player = {
    loads: [], pause() {}, async play() {},
    load() { this.loads.push(this.src) },
  }
  session.state = null
  session.message = ''
  session.useAudio(player)
})

test('le lecteur est rechargé à chaque ouverture et reste stable pendant les éditions', async () => {
  await session.refresh()
  session.playing = true
  session.scrub(7)
  session.loop = 0
  session.montageDraft = { config: {}, dir: 'old' }
  await session.refresh()
  assert.equal(session.playhead, 7)
  assert.equal(player.loads.length, 1)
  api.pick = async () => ({ path: 'B.wav' })
  api.open = async () => ({ state: 'done' })
  state = { ...state, source: 'B.wav', audioId: 2 }
  await session.relocate('B.ccproj.json', 'missing.wav')
  assert.equal(session.problem, '')
  assert.equal(session.montageDraft, null)
  assert.equal(session.playhead, 0)
  assert.equal(session.playing, false)
  assert.equal(session.loop, null)
  assert.equal(player.loads.length, 2)
  assert.notEqual(player.loads[0], player.loads[1])
  state.audioId++
  await session.openFile('wav')
  assert.equal(new Set(player.loads).size, 3)
})

test('un échec de lecture depuis la liste déclenche un message', async () => {
  await session.refresh()
  player.play = async () => { throw new Error('unsupported') }
  session.play(0)
  await Promise.resolve()
  assert.ok(session.message)
})

test('une confirmation de sauvegarde tardive ne modifie pas le concert suivant', async () => {
  state.saveState = 'pending'
  await session.refresh()
  let finish
  api.saveStatus = () => new Promise(resolve => { finish = resolve })
  const pending = [...timers][0]()
  state = { ...state, source: 'B.wav', audioId: 2, saveState: 'idle' }
  await session.refresh()
  finish({ audioId: 1, saved: '2026-09-10', saveState: 'idle' })
  await pending
  assert.equal(session.state.saved, '')
  assert.equal(session.state.audioId, 2)
})

test('un dépassement de niveau reste visible après le rendu', async () => {
  await session.exportComplete({ result: { warnings: ['Crête à 1,5 s'] } }, 'export')
  assert.equal(session.exportWarning, 'Crête à 1,5 s')
  await session.exportComplete({ result: { warnings: [] } }, 'export')
  assert.equal(session.exportWarning, '')
})
