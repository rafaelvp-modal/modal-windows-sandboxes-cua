// The conversation as a pure reducer. Events may arrive twice, or replay from the start after a
// reload, so applying any event again must change nothing.
import type { RunEvent, RunResult, RunState, RunSummary, StateChangedEvent, StepEvent } from './types'

export interface Step {
  key: string
  toolCallId: string | null
  text: string
  status: 'running' | 'done' | 'failed'
  startedAt: number
  endedAt: number | null
}

export interface Change {
  state: RunState
  at: number
  message: string | null
}

export interface Run {
  id: string
  message: string
  createdAt: number
  state: RunState
  /** State the API reported on load. It wins until the replayed history catches up with it. */
  restored: RunState | null
  changes: Change[]
  steps: Step[]
  result: RunResult | null
  /** Stop was pressed; the agent has not confirmed it yet. */
  stopping: boolean
  /** The server has the run, so its events can be followed. */
  sent: boolean
  /** The request itself never reached the server. */
  sendError: string | null
  /** HTTP status of that failure, 0 when there was no reply. */
  sendStatus: number
  /** The event stream has been down for a while. */
  stale: boolean
}

export type Action =
  | { type: 'restored'; runs: RunSummary[] }
  | { type: 'added'; id: string; message: string; at: number }
  | { type: 'resending'; id: string; newId: string }
  | { type: 'accepted'; id: string }
  | { type: 'send_failed'; id: string; error: string; status: number }
  | { type: 'stopping'; id: string; value: boolean }
  | { type: 'stale'; id: string; value: boolean }
  | { type: 'event'; id: string; event: RunEvent }
  | { type: 'cleared' }

export const isFinal = (s: RunState) => s === 'done' || s === 'failed' || s === 'cancelled'
export const isActive = (r: Run) => !isFinal(r.state) && r.sendError === null

const emptyRun = (id: string, message: string, createdAt: number): Run => ({
  id,
  message,
  createdAt,
  state: 'queued',
  restored: null,
  changes: [],
  steps: [],
  result: null,
  stopping: false,
  sent: false,
  sendError: null,
  sendStatus: 0,
  stale: false,
})

export function reducer(runs: Run[], action: Action): Run[] {
  switch (action.type) {
    case 'cleared':
      return []
    case 'restored': {
      const known = new Set(runs.map((r) => r.id))
      const older = action.runs
        .filter((r) => !known.has(r.run_id))
        .map((r) => ({
          ...emptyRun(r.run_id, r.message, Date.parse(r.created_at)),
          state: r.state,
          restored: r.state,
          sent: true,
          result: r.result ?? null,
        }))
      return older.length ? [...older, ...runs] : runs
    }
    case 'added':
      if (runs.some((r) => r.id === action.id)) return runs
      return [...runs, emptyRun(action.id, action.message, action.at)]
    case 'resending':
      return update(runs, action.id, (r) => ({ ...r, id: action.newId, sendError: null }))
    case 'accepted':
      return update(runs, action.id, (r) => ({ ...r, sent: true, sendError: null }))
    case 'send_failed':
      return update(runs, action.id, (r) => ({ ...r, sendError: action.error, sendStatus: action.status }))
    case 'stopping':
      return update(runs, action.id, (r) =>
        isFinal(r.state) || r.stopping === action.value ? r : { ...r, stopping: action.value },
      )
    case 'stale':
      return update(runs, action.id, (r) => (r.stale === action.value ? r : { ...r, stale: action.value }))
    case 'event':
      return update(runs, action.id, (r) =>
        action.event.type === 'step' ? applyStep(r, action.event) : applyState(r, action.event),
      )
  }
}

function update(runs: Run[], id: string, fn: (r: Run) => Run): Run[] {
  const i = runs.findIndex((r) => r.id === id)
  const run = runs[i]
  if (!run) return runs
  const next = fn(run)
  if (next === run) return runs
  return runs.with(i, next)
}

function applyState(run: Run, e: StateChangedEvent): Run {
  const at = Date.parse(e.at)
  const seen = run.changes.some((c) => c.at === at && c.state === e.state)
  const result = run.result ?? e.result ?? null
  if (seen && result === run.result) return run

  const changes = seen
    ? run.changes
    : [...run.changes, { state: e.state, at, message: e.message ?? null }].sort((a, b) => a.at - b.at)
  const finished = changes.find((c) => isFinal(c.state))
  const caughtUp = run.restored === null || changes.some((c) => c.state === run.restored)
  const latest = changes[changes.length - 1]!.state
  const state = finished ? finished.state : caughtUp ? latest : run.restored!
  return {
    ...run,
    changes,
    result,
    state,
    restored: caughtUp || finished ? null : run.restored,
    stopping: isFinal(state) ? false : run.stopping,
  }
}

function applyStep(run: Run, e: StepEvent): Run {
  const at = Date.parse(e.at)
  const id = e.tool_call_id ?? null
  const ended = e.status !== 'running'

  if (id === null) {
    if (run.steps.some((s) => s.toolCallId === null && s.startedAt === at && s.text === e.text)) return run
    return withSteps(run, [...run.steps, newStep(e, at)])
  }

  // A provider can reuse an id in a later attempt, so match the latest row that began by then.
  const i = run.steps.findLastIndex((s) => s.toolCallId === id && s.startedAt <= at)
  const row = run.steps[i]
  if (!row) {
    const later = run.steps.findIndex((s) => s.toolCallId === id && s.startedAt === s.endedAt)
    // The end arrived before its start: keep the row and move its start back.
    if (!ended && later >= 0) {
      return withSteps(run, run.steps.with(later, { ...run.steps[later]!, startedAt: at }))
    }
    return withSteps(run, [...run.steps, newStep(e, at)])
  }
  if (!ended) {
    if (row.startedAt === at || row.endedAt === null || at <= row.endedAt) return run
    return withSteps(run, [...run.steps, newStep(e, at)])
  }
  if (row.endedAt !== null) return run
  return withSteps(run, run.steps.with(i, { ...row, text: e.text, status: e.status, endedAt: at }))
}

const newStep = (e: StepEvent, at: number): Step => ({
  key: `${e.tool_call_id ?? e.text}@${at}`,
  toolCallId: e.tool_call_id ?? null,
  text: e.text,
  status: e.status,
  startedAt: at,
  endedAt: e.status === 'running' ? null : at,
})

const withSteps = (run: Run, steps: Step[]): Run => ({
  ...run,
  steps: steps.sort((a, b) => a.startedAt - b.startedAt),
})

// --- What the progress list shows -------------------------------------------------------------

export interface Row {
  key: string
  text: string
  status: 'running' | 'done' | 'failed' | 'stopped'
  startedAt: number
  endedAt: number | null
}

/** Desktop starts and agent steps on one timeline. Only the newest row can be running. */
export function progressRows(run: Run): Row[] {
  const rows: Row[] = []
  run.changes.forEach((c, i) => {
    if (c.state !== 'starting_desktop') return
    const next = run.changes[i + 1]
    const again = run.changes.slice(0, i).some((p) => p.state === 'starting_desktop')
    const ready = next?.state === 'searching'
    rows.push({
      key: `desktop@${c.at}`,
      text: c.message || (ready ? 'Desktop ready' : again ? 'Starting a new desktop' : 'Starting Windows'),
      status: !next ? 'running' : ready ? 'done' : next.state === 'failed' ? 'failed' : 'stopped',
      startedAt: c.at,
      endedAt: next?.at ?? null,
    })
  })
  // Added second, so a desktop start stays ahead of a step with the same time.
  rows.push(...run.steps)
  rows.sort((a, b) => a.startedAt - b.startedAt)
  const over = isFinal(run.state)
  return rows.map((row, i) => {
    const next = rows[i + 1]
    if (row.status !== 'running' || (!next && !over)) return row
    const endedAt = next?.startedAt ?? finishedAt(run)
    // Steps without an id never get an end event: the next one means they worked.
    const step = run.steps.find((s) => s.key === row.key)
    const implied = step?.toolCallId === null && (next || run.state === 'done')
    return { ...row, status: implied ? 'done' : 'stopped', endedAt }
  })
}

/** When work began, leaving out time spent in the queue. */
export const beganAt = (run: Run): number | null =>
  run.changes.find((c) => c.state === 'starting_desktop' || c.state === 'searching')?.at ?? null

export const finishedAt = (run: Run): number | null => run.changes.find((c) => isFinal(c.state))?.at ?? null

export function lastDesktopStart(run: Run): number | null {
  return run.changes.findLast((c) => c.state === 'starting_desktop')?.at ?? null
}

export function formatDuration(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000))
  if (s < 60) return `${s}s`
  return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s`
}

/** Links come from a page the agent read, so only http(s) is allowed through. */
export function safeLink(link: string | null | undefined): string | null {
  if (!link) return null
  try {
    const url = new URL(link)
    return url.protocol === 'https:' || url.protocol === 'http:' ? url.href : null
  } catch {
    return null
  }
}
