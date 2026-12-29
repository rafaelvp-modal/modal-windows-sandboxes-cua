import { describe, expect, it } from 'vitest'
import { formatDuration, isActive, progressRows, reducer, safeLink, type Run } from './runs'
import type { RunEvent, RunState } from './types'

const T0 = Date.parse('2026-12-29T10:00:00Z')
const iso = (s: number) => new Date(T0 + s * 1000).toISOString()
const state = (s: RunState, at: number, extra = {}): RunEvent => ({ type: 'state_changed', state: s, at: iso(at), ...extra })
const step = (id: string | null, status: 'running' | 'done' | 'failed', at: number, text = id ?? 'x'): RunEvent => ({
  type: 'step', at: iso(at), text, status, tool_call_id: id,
})
const play = (runs: Run[], ...events: RunEvent[]) =>
  events.reduce((acc, event) => reducer(acc, { type: 'event', id: 'r', event }), runs)
const fresh = () => reducer([], { type: 'added', id: 'r', message: 'hi', at: T0 })
const result = { outcome: 'done' as const, summary: 'Cheapest is £84', flights: [] }

const full = [
  state('queued', 0),
  state('starting_desktop', 1),
  state('searching', 20),
  step('a', 'running', 21, 'Opening site'),
  step('a', 'done', 23, 'Opened site'),
  step('b', 'running', 24, 'Typing'),
  step('b', 'failed', 26, 'Could not type'),
  step('c', 'running', 27, 'Reading prices'),
  step('c', 'done', 30, 'Read 6 prices'),
  state('done', 31, { result }),
]

describe('reducer', () => {
  it('builds the run and updates steps in place', () => {
    const [run] = play(fresh(), ...full)
    expect(run!.state).toBe('done')
    expect(run!.result).toEqual(result)
    expect(run!.steps.map((s) => [s.text, s.status])).toEqual([
      ['Opened site', 'done'], ['Could not type', 'failed'], ['Read 6 prices', 'done'],
    ])
  })

  it('ignores a complete replay, returning the same object', () => {
    const once = play(fresh(), ...full)
    expect(play(once, ...full)).toBe(once)
  })

  it('ignores a replay that starts part-way through', () => {
    const once = play(fresh(), ...full.slice(0, 6))
    expect(play(once, ...full.slice(2))).toEqual(play(fresh(), ...full))
  })

  it('gives the same rows when all states arrive before all steps', () => {
    const states = full.filter((e) => e.type === 'state_changed')
    const steps = full.filter((e) => e.type === 'step')
    expect(progressRows(play(fresh(), ...states, ...steps)[0]!)).toEqual(progressRows(play(fresh(), ...full)[0]!))
  })

  it('never leaves a final state', () => {
    const [run] = play(fresh(), state('cancelled', 5), state('searching', 6))
    expect(run!.state).toBe('cancelled')
  })

  it('does not step back while a reload replays history', () => {
    const summary = { run_id: 'r', message: 'hi', state: 'searching' as const, created_at: iso(0) }
    let runs = reducer([], { type: 'restored', runs: [summary] })
    for (const e of full.slice(0, 3)) {
      runs = play(runs, e)
      expect(runs[0]!.state).toBe('searching')
    }
    runs = play(runs, state('starting_desktop', 25))
    expect(runs[0]!.state).toBe('starting_desktop')
  })

  it('makes a new row when a later attempt reuses a tool call id', () => {
    const once = play(fresh(), step('a', 'running', 1), step('a', 'done', 2), step('a', 'running', 9), step('a', 'done', 10))
    expect(once[0]!.steps).toHaveLength(2)
    expect(play(once, step('a', 'running', 1), step('a', 'done', 2), step('a', 'running', 9), step('a', 'done', 10))).toBe(once)
  })

  it('keeps one row when an end arrives before its start', () => {
    const [run] = play(fresh(), step('a', 'done', 5), step('a', 'running', 3))
    expect(run!.steps).toMatchObject([{ status: 'done', startedAt: T0 + 3000, endedAt: T0 + 5000 }])
  })

  it('restores without duplicating runs already on screen', () => {
    const summary = { run_id: 'r', message: 'hi', state: 'queued' as const, created_at: iso(0) }
    const runs = fresh()
    expect(reducer(runs, { type: 'restored', runs: [summary] })).toBe(runs)
  })

  it('clears stopping once the run ends and treats a failed send as inactive', () => {
    let runs = reducer(fresh(), { type: 'stopping', id: 'r', value: true })
    expect(runs[0]!.stopping).toBe(true)
    runs = play(runs, state('cancelled', 4))
    expect(runs[0]!.stopping).toBe(false)
    expect(isActive(reducer(fresh(), { type: 'send_failed', id: 'r', error: 'x', status: 0 })[0]!)).toBe(false)
  })
})

describe('progressRows', () => {
  it('shows the desktop start as a row and says when it restarts', () => {
    const [run] = play(fresh(), ...full.slice(0, 4), state('starting_desktop', 30))
    expect(progressRows(run!).map((r) => [r.text, r.status])).toEqual([
      ['Desktop ready', 'done'], ['Opening site', 'stopped'], ['Starting a new desktop', 'running'],
    ])
  })

  it('marks what was in flight as stopped when the run is cancelled', () => {
    const [run] = play(fresh(), ...full.slice(0, 4), state('cancelled', 22))
    expect(progressRows(run!).at(-1)).toMatchObject({ status: 'stopped', endedAt: T0 + 22000 })
  })

  it('treats a step without an id as done once another follows', () => {
    const [run] = play(fresh(), step(null, 'running', 1, 'Looking'), step(null, 'running', 3, 'Comparing'))
    expect(progressRows(run!).map((r) => r.status)).toEqual(['done', 'running'])
  })
})

it('formats durations and allows only http links', () => {
  expect(formatDuration(48_200)).toBe('48s')
  expect(formatDuration(65_000)).toBe('1m 05s')
  expect(safeLink('https://example.com/a')).toBe('https://example.com/a')
  expect(safeLink('javascript:alert(1)')).toBeNull()
  expect(safeLink('/relative')).toBeNull()
})
