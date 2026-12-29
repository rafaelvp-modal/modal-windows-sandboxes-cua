import type { RunEvent } from './types'

const STALE_AFTER_MS = 6000
const RETRY_MS = [1000, 2000, 4000, 8000]

interface Handlers {
  onEvent(event: RunEvent): void
  /** True once the stream has been down long enough to mention it. */
  onStale(stale: boolean): void
  /** The server refused the stream, so the browser will not retry by itself. */
  onRefused(): void
}

/**
 * Follows one run. The server closes the stream every 120 s and EventSource reconnects with
 * Last-Event-ID, so a short gap is normal. After an HTTP error EventSource gives up; then this
 * opens a new one, passing the last id in the URL.
 */
export function followRun(runId: string, h: Handlers): () => void {
  let source: EventSource | null = null
  let lastId = ''
  let failures = 0
  let retry: ReturnType<typeof setTimeout> | undefined
  let staleTimer: ReturnType<typeof setTimeout> | undefined

  const healthy = () => {
    clearTimeout(staleTimer)
    staleTimer = undefined
    h.onStale(false)
  }

  const receive = (e: MessageEvent<string>) => {
    lastId = e.lastEventId || lastId
    failures = 0
    try {
      h.onEvent(JSON.parse(e.data) as RunEvent)
    } catch {
      // One malformed event must not end the stream.
    }
  }

  const open = () => {
    const query = lastId ? `?last_event_id=${encodeURIComponent(lastId)}` : ''
    const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events${query}`)
    source = es
    es.addEventListener('state_changed', receive)
    es.addEventListener('step', receive)
    es.onopen = healthy
    es.onerror = () => {
      staleTimer ??= setTimeout(() => h.onStale(true), STALE_AFTER_MS)
      if (es.readyState !== EventSource.CLOSED) return
      if (failures === 0) h.onRefused()
      retry = setTimeout(open, RETRY_MS[Math.min(failures++, RETRY_MS.length - 1)])
    }
  }

  open()
  return () => {
    source?.close()
    clearTimeout(retry)
    clearTimeout(staleTimer)
  }
}
