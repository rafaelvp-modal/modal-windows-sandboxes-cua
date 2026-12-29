// Mirrors windows_cua/models.py and docs/CONTRACT.md.
export type RunState = 'queued' | 'starting_desktop' | 'searching' | 'done' | 'failed' | 'cancelled'

export interface Flight {
  airline: string
  departure: string
  arrival: string
  stops: number
  price: string
  link?: string | null
}

export interface RunResult {
  outcome: 'done' | 'failed' | 'cancelled'
  summary: string
  flights: Flight[]
  error?: string | null
}

export interface StateChangedEvent {
  type: 'state_changed'
  state: RunState
  at: string
  message?: string | null
  result?: RunResult | null
}

export interface StepEvent {
  type: 'step'
  at: string
  text: string
  status: 'running' | 'done' | 'failed'
  tool_call_id?: string | null
}

export type RunEvent = StateChangedEvent | StepEvent

export interface RunSummary {
  run_id: string
  message: string
  state: RunState
  created_at: string
  result?: RunResult | null
}

export type DesktopResponse =
  | { status: 'ready'; ws_url: string; sandbox_id: string }
  | { status: 'none' }
