import { useId, useState } from 'react'
import { beganAt, finishedAt, formatDuration, isFinal, progressRows, type Row, type Run } from '../runs'
import { useNow } from '../useNow'
import { Icon, Spinner } from './Icon'
import { Results } from './Results'

interface Props {
  run: Run
  /** Another search in this session is ahead of it. */
  waiting: boolean
  onRetry: () => void
  onCancel: () => void
  onShowSteps: () => void
}

export function RunView({ run, waiting, onRetry, onCancel, onShowSteps }: Props) {
  return (
    <article className="run">
      <p className="message">{run.message}</p>
      <p className="sr-only" role="status">
        {announcement(run)}
      </p>
      {run.sendError !== null ? (
        <div className="outcome outcome-failed">
          <p>
            <strong>Not sent.</strong> {run.sendError}
          </p>
          <button className="btn" onClick={onRetry}>
            Try again
          </button>
        </div>
      ) : (
        <>
          {run.state === 'queued' && (
            <div className="row muted">
              {waiting ? <span className="dot" /> : <Spinner />}
              <span className="grow">
                {run.stopping ? 'Cancelling…' : waiting ? 'Queued. Starts after the current search.' : 'Queued'}
              </span>
              {waiting && !run.stopping && (
                <button className="link-btn" onClick={onCancel}>
                  Cancel
                </button>
              )}
            </div>
          )}
          <Progress run={run} onShowSteps={onShowSteps} />
          {run.stale && !isFinal(run.state) && <p className="row muted">Reconnecting to progress updates…</p>}
          {isFinal(run.state) && <Outcome run={run} onRetry={onRetry} />}
        </>
      )}
    </article>
  )
}

function announcement(run: Run): string {
  if (run.sendError !== null) return ''
  if (run.stopping) return 'Stopping'
  switch (run.state) {
    case 'queued':
      return 'Queued'
    case 'starting_desktop':
      return 'Starting Windows'
    case 'searching':
      return 'Searching'
    case 'done':
      return `Search finished. ${countFlights(run)}`
    case 'failed':
      return 'Search failed'
    case 'cancelled':
      return 'Search stopped'
  }
}

const countFlights = (run: Run) => {
  const n = run.result?.flights.length ?? 0
  return n === 1 ? '1 flight' : `${n} flights`
}

function Progress({ run, onShowSteps }: { run: Run; onShowSteps: () => void }) {
  const [open, setOpen] = useState(false)
  const listId = useId()
  const rows = progressRows(run)
  const over = isFinal(run.state)
  const now = useNow(!over && rows.length > 0)

  if (!over) {
    if (run.state === 'queued') return null
    // Between two steps the agent is choosing its next action.
    const thinking = run.state === 'searching' && rows.at(-1)?.status !== 'running'
    return (
      <ol className="steps">
        {rows.map((row) => (
          <StepRow key={row.key} row={row} now={now} />
        ))}
        {(thinking || rows.length === 0) && (
          <li className="step muted">
            <Spinner />
            <span className="grow">{run.stopping ? 'Stopping' : rows.length ? 'Choosing the next step' : 'Catching up'}</span>
          </li>
        )}
      </ol>
    )
  }

  // After a reload a finished run comes back without its steps. They are one request away.
  const missing = rows.length === 0
  const end = finishedAt(run)
  const began = beganAt(run)
  if (missing && end !== null) return null
  const label = missing
    ? open
      ? 'Loading steps…'
      : 'Show steps'
    : [`${rows.length} ${rows.length === 1 ? 'step' : 'steps'}`, began && end ? formatDuration(end - began) : null]
        .filter(Boolean)
        .join(' · ')
  return (
    <div>
      <button
        className="link-btn disclosure"
        aria-expanded={open}
        aria-controls={listId}
        onClick={() => {
          if (missing) onShowSteps()
          setOpen(!open)
        }}
      >
        <Icon name="chevron" size={14} />
        {label}
      </button>
      <ol className="steps" id={listId} hidden={!open || missing}>
        {rows.map((row) => (
          <StepRow key={row.key} row={row} now={now} />
        ))}
      </ol>
    </div>
  )
}

const STATUS_TEXT = { running: 'Running', done: 'Done', failed: 'Failed', stopped: 'Interrupted' } as const

function StepRow({ row, now }: { row: Row; now: number }) {
  const ms = (row.endedAt ?? now) - row.startedAt
  return (
    <li className={`step step-${row.status}`}>
      {row.status === 'running' ? (
        <Spinner />
      ) : (
        <Icon name={row.status === 'done' ? 'check' : row.status === 'failed' ? 'cross' : 'dash'} />
      )}
      <span className="sr-only">{STATUS_TEXT[row.status]}: </span>
      <span className="grow">{row.text}</span>
      {ms >= 1000 && <span className="time">{formatDuration(ms)}</span>}
    </li>
  )
}

function Outcome({ run, onRetry }: { run: Run; onRetry: () => void }) {
  if (run.state === 'done') {
    const { summary = '', flights = [] } = run.result ?? {}
    return (
      <div className="answer">
        <p>{summary || (flights.length ? `Found ${countFlights(run)}.` : 'No matching flights.')}</p>
        {flights.length > 0 && <Results flights={flights} />}
      </div>
    )
  }
  const failed = run.state === 'failed'
  const why = run.result?.error || run.changes.at(-1)?.message
  return (
    <div className={`outcome ${failed ? 'outcome-failed' : ''}`}>
      <p>
        <strong>{failed ? 'Search failed.' : 'Search stopped.'}</strong>{' '}
        {failed ? why || 'The agent could not finish it.' : run.result?.summary}
      </p>
      <button className="btn" onClick={onRetry}>
        Try again
      </button>
    </div>
  )
}
