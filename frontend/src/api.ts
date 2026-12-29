import type { DesktopResponse, RunState, RunSummary } from './types'

export class ApiError extends Error {
  constructor(
    /** 0 when the server could not be reached. */
    readonly status: number,
    message: string,
  ) {
    super(message)
  }
}

/** Browser clock minus server clock, in ms. Elapsed times mix both. */
let skew = 0
export const serverNow = () => Date.now() - skew

async function request(path: string, init?: RequestInit): Promise<Response> {
  let res: Response
  try {
    res = await fetch(path, { credentials: 'same-origin', cache: 'no-store', ...init })
  } catch {
    throw new ApiError(0, "Can't reach the server. Check your connection and try again.")
  }
  const date = Date.parse(res.headers.get('date') ?? '')
  // The header has one-second resolution, so ignore small differences.
  if (!Number.isNaN(date)) skew = Math.abs(Date.now() - date) > 2000 ? Date.now() - date : 0
  if (res.ok) return res
  const detail = await res
    .json()
    .then((b: { detail?: unknown }) => (typeof b.detail === 'string' ? b.detail : ''))
    .catch(() => '')
  throw new ApiError(res.status, detail || `Something went wrong (${res.status}). Try again.`)
}

const post = (path: string, body?: unknown) =>
  request(path, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body ?? {}),
  })

export const api = {
  auth: async (key: string) => void (await post('/api/auth', { key })),
  me: async () => (await (await request('/api/me')).json()) as { authenticated: boolean },
  createSession: async () => (await (await post('/api/sessions')).json()) as { session_id: string },
  /** Starts the agent's container early, so the first search begins sooner. */
  warm: async (sid: string) => void (await post(`/api/sessions/${encodeURIComponent(sid)}/warm`)),
  session: async (sid: string) =>
    (await (await request(`/api/sessions/${encodeURIComponent(sid)}`)).json()) as {
      session_id: string
      runs: RunSummary[]
    },
  deleteSession: async (sid: string) =>
    void (await request(`/api/sessions/${encodeURIComponent(sid)}`, { method: 'DELETE' })),
  startRun: async (sid: string, run_id: string, message: string) =>
    (await (await post(`/api/sessions/${encodeURIComponent(sid)}/runs`, { run_id, message })).json()) as {
      run_id: string
      state: RunState
    },
  cancelRun: async (rid: string) => void (await post(`/api/runs/${encodeURIComponent(rid)}/cancel`)),
  desktop: async (sid: string) =>
    (await (await request(`/api/sessions/${encodeURIComponent(sid)}/desktop`)).json()) as DesktopResponse,
}
