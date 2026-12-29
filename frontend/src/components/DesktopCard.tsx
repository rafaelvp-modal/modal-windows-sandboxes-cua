import { useEffect, useRef, useState, type ReactNode } from 'react'
import { DesktopConnection, type DesktopPhase } from '../desktop'
import { beganAt, formatDuration, lastDesktopStart, type Run } from '../runs'
import { useNow } from '../useNow'
import { Icon, Panes, Spinner } from './Icon'

type View = 'idle' | 'queued' | 'starting' | 'connecting' | 'live' | 'reconnecting' | 'ended' | 'paused' | 'error'

const LABELS: Record<View, string> = {
  idle: 'No desktop yet',
  queued: 'Queued',
  starting: 'Starting Windows',
  connecting: 'Connecting',
  live: 'Live',
  reconnecting: 'Reconnecting',
  ended: 'Desktop ended',
  paused: 'Paused',
  error: "Can't show the desktop",
}

/** The connection knows about the picture, the run knows why there isn't one yet. */
function viewOf(phase: DesktopPhase, run: Run | undefined): View {
  if (phase === 'live' || phase === 'error' || phase === 'paused') return phase
  if (run?.state === 'starting_desktop') return 'starting'
  if (run?.state === 'searching') return phase === 'reconnecting' ? 'reconnecting' : 'connecting'
  if (phase !== 'none') return phase
  return run ? 'queued' : 'idle'
}

interface Props {
  sid: string | null
  /** The search in progress, if there is one. */
  run: Run | undefined
  onUnauthorized: () => void
}

export function DesktopCard({ sid, run, onUnauthorized }: Props) {
  const stage = useRef<HTMLDivElement>(null)
  const host = useRef<HTMLDivElement>(null)
  const still = useRef<HTMLCanvasElement>(null)
  const connection = useRef<DesktopConnection | null>(null)
  const [phase, setPhase] = useState<DesktopPhase>('none')
  const [fullscreen, setFullscreen] = useState(false)

  const running = run !== undefined && run.sent && run.state !== 'queued'
  const runningRef = useRef(running)
  runningRef.current = running
  const unauthorized = useRef(onUnauthorized)
  unauthorized.current = onUnauthorized

  useEffect(() => {
    if (!sid) return
    const c = new DesktopConnection(sid, host.current!, still.current!, setPhase, (e) => {
      if (e.status === 401) unauthorized.current()
    })
    connection.current = c
    c.start(runningRef.current)
    return () => {
      connection.current = null
      c.dispose()
    }
  }, [sid])

  useEffect(() => connection.current?.setActive(running), [running])
  useEffect(() => {
    if (run?.state === 'searching') void connection.current?.checkSandbox()
  }, [run?.id, run?.state])

  useEffect(() => {
    const onChange = () => setFullscreen(document.fullscreenElement === stage.current)
    document.addEventListener('fullscreenchange', onChange)
    return () => document.removeEventListener('fullscreenchange', onChange)
  }, [])

  const view = viewOf(phase, run)
  const now = useNow(run !== undefined)
  const began = run && beganAt(run)
  const started = run && lastDesktopStart(run)
  const hasStill = phase === 'reconnecting' || phase === 'ended' || phase === 'paused'

  return (
    <section className="desktop" aria-label="Windows desktop">
      <div className="card">
        <header className="card-head">
          <span className={`dot dot-${view}`} />
          <h2 role="status">{LABELS[view]}</h2>
          <span className="tag">View only</span>
          <span className="grow" />
          {began != null && (
            <span className="time" title="Time since the search began">
              {formatDuration(now - began)}
            </span>
          )}
          {document.fullscreenEnabled && (
            <button
              className="btn btn-icon btn-quiet"
              aria-label="Full screen"
              title="Full screen"
              disabled={view !== 'live'}
              onClick={() => stage.current?.requestFullscreen().catch(() => {})}
            >
              <Icon name="expand" />
            </button>
          )}
        </header>
        <div className={`stage ${view === 'live' || hasStill ? 'stage-screen' : ''}`} ref={stage}>
          {view === 'live' && <span className="sr-only">Live picture of the agent's Windows desktop.</span>}
          <canvas className="still" ref={still} hidden={!hasStill} aria-hidden="true" />
          {/* inert: noVNC can never take the keyboard or the pointer from the page. */}
          <div className="screen" ref={host} inert style={{ visibility: view === 'live' ? 'visible' : 'hidden' }} />
          {view !== 'live' && (
            <Overlay view={view} run={run} elapsed={started ? now - started : 0} onRetry={() => connection.current?.retry()} />
          )}
          {fullscreen && (
            <button className="btn exit-fullscreen" onClick={() => void document.exitFullscreen()}>
              <Icon name="shrink" />
              Exit full screen
            </button>
          )}
        </div>
      </div>
    </section>
  )
}

interface OverlayProps {
  view: Exclude<View, 'live'>
  run: Run | undefined
  elapsed: number
  onRetry: () => void
}

function Overlay({ view, run, elapsed, onRetry }: OverlayProps) {
  const again = (run?.changes.filter((c) => c.state === 'starting_desktop').length ?? 0) > 1
  const retry = (
    <button className="btn" onClick={onRetry}>
      Try again
    </button>
  )
  const content: Record<typeof view, ReactNode> = {
    idle: (
      <>
        <Icon name="monitor" size={28} />
        <p>The desktop starts with your first search.</p>
      </>
    ),
    queued: (
      <>
        <Panes />
        <p>Waiting for the agent</p>
      </>
    ),
    starting: (
      <>
        <Panes />
        <p>{again ? 'Starting a new desktop' : 'Starting Windows'}</p>
        {elapsed > 30_000 && <p className="hint">Taking longer than usual</p>}
      </>
    ),
    connecting: (
      <>
        <Panes />
        <p>Connecting to the desktop</p>
      </>
    ),
    reconnecting: (
      <>
        <Spinner />
        <p>Lost the picture. Reconnecting</p>
        {run && <p className="hint">The search carries on without it.</p>}
      </>
    ),
    ended: (
      <>
        <p>The desktop has ended.</p>
        <p className="hint">Your next search starts a new one.</p>
        {retry}
      </>
    ),
    paused: <p>Paused while this tab was in the background.</p>,
    error: (
      <>
        <p>This browser couldn't open the live view.</p>
        <p className="hint">The search still works without it.</p>
        {retry}
      </>
    ),
  }
  return <div className="overlay">{content[view]}</div>
}
