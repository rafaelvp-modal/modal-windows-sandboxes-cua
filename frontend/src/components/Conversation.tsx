import { useEffect, useRef } from 'react'
import { isActive, type Run } from '../runs'
import { RunView } from './RunView'
import { Spinner } from './Icon'

const EXAMPLES = [
  'London to Lisbon on 14 March, one way, cheapest first',
  'Direct flights from New York to Paris next Friday',
  'Berlin to Tokyo in April, one stop at most',
]

interface Props {
  runs: Run[]
  loading: boolean
  loadError: string | null
  onReload: () => void
  onExample: (message: string) => void
  onRetry: (run: Run) => void
  onCancel: (id: string) => void
  onShowSteps: (id: string) => void
}

export function Conversation({ runs, loading, loadError, onReload, onExample, onRetry, onCancel, onShowSteps }: Props) {
  const scroller = useRef<HTMLDivElement>(null)
  const pinned = useRef(true)
  const lastTop = useRef(0)

  // Follow new content, unless the reader has scrolled up.
  useEffect(() => {
    const el = scroller.current
    const content = el?.firstElementChild
    if (!el || !content) return
    const observer = new ResizeObserver(() => {
      if (pinned.current) el.scrollTop = el.scrollHeight
    })
    observer.observe(content)
    return () => observer.disconnect()
  }, [])
  useEffect(() => {
    pinned.current = true
    if (scroller.current) scroller.current.scrollTop = scroller.current.scrollHeight
  }, [runs.length])

  const current = runs.find(isActive)
  return (
    <div
      className="scroller"
      ref={scroller}
      onScroll={(e) => {
        const el = e.currentTarget
        // Only moving up unpins: content growing below also leaves a gap.
        if (el.scrollHeight - el.scrollTop - el.clientHeight < 48) pinned.current = true
        else if (el.scrollTop < lastTop.current) pinned.current = false
        lastTop.current = el.scrollTop
      }}
    >
      <div className="thread">
        {loading && runs.length === 0 && (
          <p className="muted row">
            <Spinner /> Loading your session…
          </p>
        )}
        {loadError && (
          <div className="outcome">
            <p className="error-text">{loadError}</p>
            <button className="btn" onClick={onReload}>
              Try again
            </button>
          </div>
        )}
        {!loading && !loadError && runs.length === 0 && (
          <section className="empty">
            <h2>Search for flights</h2>
            <p>An agent looks them up in a browser on a Windows desktop. Watch it work, then get a table of results.</p>
            <ul>
              {EXAMPLES.map((text) => (
                <li key={text}>
                  <button className="example" onClick={() => onExample(text)}>
                    {text}
                  </button>
                </li>
              ))}
            </ul>
          </section>
        )}
        {runs.map((run) => (
          <RunView
            key={run.id}
            run={run}
            waiting={isActive(run) && run !== current}
            onRetry={() => onRetry(run)}
            onCancel={() => onCancel(run.id)}
            onShowSteps={() => onShowSteps(run.id)}
          />
        ))}
      </div>
    </div>
  )
}
