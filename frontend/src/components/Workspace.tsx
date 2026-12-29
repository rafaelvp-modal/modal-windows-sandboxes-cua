import { useCallback, useEffect, useReducer, useRef, useState, type Dispatch } from 'react'
import { api, ApiError, serverNow } from '../api'
import { followRun } from '../events'
import { isActive, isFinal, reducer, type Action, type Run } from '../runs'
import { Composer } from './Composer'
import { Conversation } from './Conversation'
import { DesktopCard } from './DesktopCard'

const SESSION_KEY = 'windows-sandboxes.session'
/** Later ones are queued anyway, and each stream holds a connection. */
const MAX_STREAMS = 3

/** The agent's container stays up for 5 minutes. */
const WARM_MS = 4 * 60_000

const readSession = () => {
  try {
    return localStorage.getItem(SESSION_KEY)
  } catch {
    return null
  }
}
const writeSession = (sid: string | null) => {
  try {
    if (sid) localStorage.setItem(SESSION_KEY, sid)
    else localStorage.removeItem(SESSION_KEY)
  } catch {
    // Private mode: the session just won't survive a reload.
  }
}

export function Workspace({ onUnauthorized }: { onUnauthorized: () => void }) {
  const [sid, setSidState] = useState(readSession)
  const [runs, dispatch] = useReducer(reducer, [])
  const [loading, setLoading] = useState(sid !== null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [replaying, setReplaying] = useState<ReadonlySet<string>>(new Set())
  const [confirming, setConfirming] = useState(false)
  const [ending, setEnding] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const sidRef = useRef(sid)
  const creating = useRef<Promise<string> | null>(null)
  /** Sends go out one at a time so messages reach the server in order. */
  const sending = useRef<Promise<unknown>>(Promise.resolve())

  const setSid = useCallback((next: string | null) => {
    sidRef.current = next
    writeSession(next)
    setSidState(next)
  }, [])

  const load = useCallback(async () => {
    const id = sidRef.current
    if (!id) return
    setLoading(true)
    setLoadError(null)
    try {
      const session = await api.session(id)
      if (sidRef.current === id) dispatch({ type: 'restored', runs: session.runs })
    } catch (e) {
      const err = e as ApiError
      if (err.status === 401) return onUnauthorized()
      if (err.status === 404) setSid(null)
      else setLoadError(err.message)
    }
    setLoading(false)
  }, [onUnauthorized, setSid])

  useEffect(() => void load(), [load])

  const ensureSession = async () => {
    if (sidRef.current) return sidRef.current
    creating.current ??= api
      .createSession()
      .then((s) => {
        setSid(s.session_id)
        return s.session_id
      })
      .finally(() => (creating.current = null))
    return creating.current
  }

  // Have the agent ready by the time someone has typed. It only saves time, so failures are
  // ignored: sending a message reports the same problems.
  const warmed = useRef<{ sid: string; at: number } | null>(null)
  const warm = async () => {
    try {
      const id = await ensureSession()
      const last = warmed.current
      if (last?.sid === id && Date.now() - last.at < WARM_MS) return
      warmed.current = { sid: id, at: Date.now() }
      await api.warm(id)
    } catch {
      warmed.current = null
    }
  }
  useEffect(() => {
    if (!loading && !loadError) void warm()
  }, [sid, loading, loadError])

  const deliver = (id: string, message: string) => {
    sending.current = sending.current.then(async () => {
      try {
        await api.startRun(await ensureSession(), id, message)
        dispatch({ type: 'accepted', id })
      } catch (e) {
        const err = e as ApiError
        if (err.status === 401) onUnauthorized()
        if (err.status === 404) setSid(null)
        const error =
          err.status === 404
            ? 'This session has ended. Try again to start a new one.'
            : err.message
        dispatch({ type: 'send_failed', id, error, status: err.status })
      }
    })
  }

  const send = (message: string) => {
    const id = crypto.randomUUID()
    setNotice(null)
    dispatch({ type: 'added', id, message, at: serverNow() })
    deliver(id, message)
  }

  const tryAgain = (run: Run) => {
    if (run.sendError === null) return send(run.message)
    // Without a reply the request may have got through, so keep the id: the server won't run it
    // twice. After a server error that id is already marked as failed, so use a new one.
    const newId = run.sendStatus >= 500 ? crypto.randomUUID() : run.id
    dispatch({ type: 'resending', id: run.id, newId })
    deliver(newId, run.message)
  }

  const stop = async (id: string) => {
    dispatch({ type: 'stopping', id, value: true })
    try {
      await sending.current // It may not have reached the server yet.
      await api.cancelRun(id)
    } catch (e) {
      const err = e as ApiError
      if (err.status === 401) onUnauthorized()
      dispatch({ type: 'stopping', id, value: false })
      setNotice(`Couldn't stop the search. ${err.message}`)
    }
  }

  const active = runs.filter(isActive)
  const current = active[0]
  const busy = current !== undefined
  useEffect(() => {
    if (!busy) setConfirming(false)
  }, [busy])

  const newSession = async () => {
    setConfirming(false)
    setNotice(null)
    const id = sidRef.current
    if (id) {
      setEnding(true)
      try {
        await api.deleteSession(id)
      } catch (e) {
        const err = e as ApiError
        if (err.status === 401) return onUnauthorized()
        if (err.status !== 404) {
          setEnding(false)
          setNotice(`Couldn't end the session. ${err.message}`)
          return
        }
      }
      setEnding(false)
    }
    setSid(null)
    dispatch({ type: 'cleared' })
    setReplaying(new Set())
  }

  const following = [
    ...active.filter((r) => r.sent).slice(0, MAX_STREAMS).map((r) => r.id),
    ...runs.filter((r) => isFinal(r.state) && replaying.has(r.id)).map((r) => r.id),
  ]

  return (
    <div className="app">
      <header className="topbar">
        <h1>Windows Sandboxes</h1>
        {confirming && current ? (
          <div className="confirm" role="group" aria-label="End this session?">
            <span>This stops the search and closes the desktop.</span>
            <button className="btn" onClick={() => setConfirming(false)} autoFocus>
              Keep going
            </button>
            <button className="btn btn-danger" onClick={() => void newSession()}>
              End session
            </button>
          </div>
        ) : (
          <button
            className="btn"
            disabled={ending || runs.length === 0}
            onClick={() => (current ? setConfirming(true) : void newSession())}
          >
            {ending ? 'Ending…' : 'New session'}
          </button>
        )}
      </header>

      {/* The desktop comes first so it leads on small screens; the grid puts it on the right. */}
      <DesktopCard key={sid ?? 'none'} sid={sid} run={current} onUnauthorized={onUnauthorized} />

      <main className="chat" aria-label="Conversation" onFocus={() => void warm()}>
        <Conversation
          runs={runs}
          loading={loading}
          loadError={loadError}
          onReload={() => void load()}
          onExample={send}
          onRetry={tryAgain}
          onCancel={(id) => void stop(id)}
          onShowSteps={(id) => setReplaying((s) => new Set(s).add(id))}
        />
        {notice && (
          <p className="notice error-text" role="alert">
            {notice}
          </p>
        )}
        <Composer
          disabled={loading || ending || loadError !== null}
          running={busy}
          stopping={current?.stopping ?? false}
          onSend={send}
          onStop={() => current && void stop(current.id)}
        />
      </main>
      {following.map((id) => (
        <Follow
          key={id}
          id={id}
          dispatch={dispatch}
          onRefused={() => {
            // EventSource hides the status code, so ask an endpoint that shows it.
            api.me().then((m) => !m.authenticated && onUnauthorized(), () => {})
          }}
        />
      ))}
    </div>
  )
}

interface FollowProps {
  id: string
  dispatch: Dispatch<Action>
  onRefused: () => void
}

/** Holds one event stream open for as long as it is mounted. */
function Follow({ id, dispatch, onRefused }: FollowProps) {
  const refused = useRef(onRefused)
  refused.current = onRefused
  useEffect(() => {
    const stop = followRun(id, {
      onEvent: (event) => {
        dispatch({ type: 'event', id, event })
        // The final state is the last event. Closing here keeps EventSource from reconnecting.
        if (event.type === 'state_changed' && isFinal(event.state)) stop()
      },
      onStale: (value) => dispatch({ type: 'stale', id, value }),
      onRefused: () => refused.current(),
    })
    return stop
  }, [id, dispatch])
  return null
}
