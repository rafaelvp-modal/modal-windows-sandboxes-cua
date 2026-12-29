// Keeps one view-only VNC connection to the session's desktop. Plain class: React only renders it.
import type RFB from '@novnc/novnc'
import { api, ApiError } from './api'

export type DesktopPhase =
  | 'none' // no desktop to show
  | 'connecting'
  | 'live'
  | 'reconnecting' // was live, trying again
  | 'ended'
  | 'paused' // tab hidden for a while
  | 'error' // can't stream in this browser

const POLL_MS = 1500
const CONNECT_TIMEOUT_MS = 15_000
const BLACK_FRAME_MS = 3000
const HIDDEN_MS = 60_000
const BACKOFF_MS = [500, 1000, 2000, 4000, 8000]
/** With no run in progress, stop after this many failures: the desktop is gone. */
const IDLE_ATTEMPTS = 3

// Without these the server draws the pointer into the picture, so viewers can see the agent's mouse.
const CURSOR_ENCODINGS = new Set([-239, 0x574d5664])

let rfbModule: Promise<typeof RFB> | undefined
function loadRfb(): Promise<typeof RFB> {
  rfbModule ??= import('@novnc/novnc').then(({ default: Rfb }) => {
    const messages = (Rfb as unknown as { messages: { clientEncodings(sock: unknown, encs: number[]): void } }).messages
    const original = messages.clientEncodings
    messages.clientEncodings = (sock, encs) => original(sock, encs.filter((e) => !CURSOR_ENCODINGS.has(e)))
    return Rfb
  })
  rfbModule.catch(() => (rfbModule = undefined))
  return rfbModule
}

export class DesktopConnection {
  phase: DesktopPhase = 'none'

  private rfb: RFB | null = null
  private canvas: HTMLCanvasElement | null = null
  private sandboxId: string | null = null
  private wasLive = false
  private active = false
  private failures = 0
  /** Bumped to make replies and events from an older connection harmless. */
  private epoch = 0
  private timer: ReturnType<typeof setTimeout> | undefined
  private frameTimer: ReturnType<typeof setTimeout> | undefined
  private hiddenTimer: ReturnType<typeof setTimeout> | undefined

  constructor(
    private readonly sid: string,
    private readonly host: HTMLElement,
    /** Holds the last picture while there is no connection. */
    private readonly still: HTMLCanvasElement,
    private readonly onPhase: (phase: DesktopPhase) => void,
    private readonly onError: (e: ApiError) => void,
  ) {
    document.addEventListener('visibilitychange', this.onVisibility)
  }

  start(active: boolean) {
    this.active = active
    // One look even when nothing is running: a reload may find the desktop still up.
    if (document.hidden) this.onVisibility()
    void this.connect()
  }

  setActive(active: boolean) {
    if (this.active === active) return
    this.active = active
    if (active && !this.rfb && this.phase !== 'paused' && this.phase !== 'error') this.retry()
  }

  /** The agent may have moved to a new desktop while the old socket still looks open. */
  async checkSandbox() {
    if (!this.rfb) return
    const epoch = this.epoch
    const found = await api.desktop(this.sid).catch(() => null)
    if (epoch !== this.epoch || found?.status !== 'ready' || found.sandbox_id === this.sandboxId) return
    this.drop()
    this.failures = 0
    this.set('reconnecting')
    void this.connect()
  }

  retry() {
    this.drop()
    this.failures = 0
    void this.connect()
  }

  dispose() {
    document.removeEventListener('visibilitychange', this.onVisibility)
    clearTimeout(this.hiddenTimer)
    this.drop()
  }

  private set(phase: DesktopPhase) {
    if (this.phase === phase) return
    this.phase = phase
    this.onPhase(phase)
  }

  private schedule(ms: number) {
    clearTimeout(this.timer)
    this.timer = setTimeout(() => void this.connect(), ms)
  }

  private async connect() {
    const epoch = ++this.epoch
    try {
      const [found, Rfb] = await Promise.all([api.desktop(this.sid), loadRfb()])
      if (epoch !== this.epoch) return
      if (found.status === 'none') {
        this.set(this.wasLive ? (this.active ? 'reconnecting' : 'ended') : 'none')
        if (this.active) this.schedule(POLL_MS)
        return
      }
      if (found.sandbox_id !== this.sandboxId) this.failures = 0
      this.sandboxId = found.sandbox_id
      this.set(this.wasLive ? 'reconnecting' : 'connecting')
      this.open(Rfb, found.ws_url, epoch)
    } catch (e) {
      if (epoch !== this.epoch) return
      if (!(e instanceof ApiError)) return this.set('error')
      if (e.status === 401 || e.status === 404) {
        this.set(this.wasLive ? 'ended' : 'none')
        this.onError(e)
        return
      }
      this.failed()
    }
  }

  private open(Rfb: typeof RFB, url: string, epoch: number) {
    let rfb: RFB
    try {
      rfb = new Rfb(this.host, url, { shared: true, wsProtocols: ['binary'] })
    } catch {
      return this.set('error')
    }
    this.rfb = rfb
    this.canvas = this.host.querySelector('canvas')
    this.canvas?.setAttribute('aria-hidden', 'true')
    rfb.viewOnly = true
    rfb.scaleViewport = true
    rfb.focusOnClick = false
    rfb.background = 'transparent'

    this.timer = setTimeout(() => epoch === this.epoch && this.lost(), CONNECT_TIMEOUT_MS)
    rfb.addEventListener('connect', () => {
      if (epoch !== this.epoch) return
      clearTimeout(this.timer)
      this.awaitPicture(performance.now())
    })
    const lost = () => epoch === this.epoch && this.lost()
    rfb.addEventListener('disconnect', () => {
      if (this.rfb === rfb) this.rfb = null // Already closed, so drop() must not close it again.
      lost()
    })
    rfb.addEventListener('securityfailure', lost)
    rfb.addEventListener('credentialsrequired', lost)
  }

  /** The first frame is often black. Wait for a real one, but not for long. */
  private awaitPicture(since: number) {
    if (hasPicture(this.canvas) || performance.now() - since > BLACK_FRAME_MS) {
      this.failures = 0
      this.wasLive = true
      this.set('live')
      return
    }
    this.frameTimer = setTimeout(() => this.awaitPicture(since), 150)
  }

  private lost() {
    this.drop()
    this.failed()
  }

  private failed() {
    if (!this.active && this.failures >= IDLE_ATTEMPTS) return this.set('ended')
    this.set(this.wasLive ? 'reconnecting' : 'connecting')
    this.schedule(BACKOFF_MS[Math.min(this.failures++, BACKOFF_MS.length - 1)]!)
  }

  private drop() {
    this.epoch++
    clearTimeout(this.timer)
    clearTimeout(this.frameTimer)
    if (this.phase === 'live') this.keepStill()
    const rfb = this.rfb
    this.rfb = null
    this.canvas = null
    try {
      rfb?.disconnect()
    } catch {
      // Already closed.
    }
  }

  private keepStill() {
    if (!this.canvas?.width) return
    this.still.width = this.canvas.width
    this.still.height = this.canvas.height
    this.still.getContext('2d')?.drawImage(this.canvas, 0, 0)
  }

  // An open viewer keeps a paid desktop awake, so a forgotten tab lets go of it.
  private onVisibility = () => {
    if (document.hidden) {
      // Browsers can repeat this event while hidden. Keep counting from the first.
      this.hiddenTimer ??= setTimeout(() => {
        this.hiddenTimer = undefined
        if (this.phase === 'ended' || this.phase === 'error') return
        this.drop()
        this.set('paused')
      }, HIDDEN_MS)
      return
    }
    clearTimeout(this.hiddenTimer)
    this.hiddenTimer = undefined
    if (this.phase === 'paused') {
      this.set(this.wasLive ? 'reconnecting' : 'connecting')
      this.retry()
    }
  }
}

const probe = document.createElement('canvas')
probe.width = 32
probe.height = 18
function hasPicture(canvas: HTMLCanvasElement | null): boolean {
  if (!canvas?.width) return false
  const ctx = probe.getContext('2d', { willReadFrequently: true })
  if (!ctx) return true
  ctx.clearRect(0, 0, probe.width, probe.height)
  ctx.drawImage(canvas, 0, 0, probe.width, probe.height)
  const { data } = ctx.getImageData(0, 0, probe.width, probe.height)
  for (let i = 0; i < data.length; i += 4) if (data[i]! + data[i + 1]! + data[i + 2]! > 48) return true
  return false
}
