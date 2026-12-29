// Stand-in for the Python API (docs/CONTRACT.md), for frontend work only.
//
//   npm run mock          then, in another terminal:  npm run dev
//
// Words in a message change what happens: "fail", "lost" (the desktop dies mid-search), "slow"
// (Windows takes 30 s), "empty" (no flights). MOCK_LIMIT=1 makes a second session return 429.
// MOCK_KEY=secret turns on the access-key screen. MOCK_SSE_S sets how long a stream stays open.
// POST /api/_mock/drop cuts every desktop connection; add ?gone=1 to end the desktops too.
import { randomUUID } from 'node:crypto'
import { createServer } from 'node:http'
import { WebSocketServer } from 'ws'
import { serveDesktop } from './fake-desktop.mjs'

const PORT = Number(process.env.PORT || 8790)
const KEY = process.env.MOCK_KEY || ''
const LIMIT = Number(process.env.MOCK_LIMIT || 20)
const SSE_MS = Number(process.env.MOCK_SSE_S || 120) * 1000

const sessions = new Map() // sid -> { id, runs, desktop, queue }
const runs = new Map() // rid -> run
const tokens = new Map() // one-time token -> desktop
const sockets = new Set()
const users = new Set()

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const FINAL = new Set(['done', 'failed', 'cancelled'])

class Stopped extends Error {}

// --- The scripted agent -----------------------------------------------------------------------

function move(run, state, message = null) {
  run.state = state
  run.states.push({ type: 'state_changed', state, at: new Date().toISOString(), message, result: FINAL.has(state) ? run.result : null })
}

function finish(run, outcome, extra = {}) {
  run.result = { outcome, summary: '', flights: [], error: null, ...extra }
  move(run, outcome)
}

async function pause(run, ms) {
  for (const end = Date.now() + ms; Date.now() < end; await sleep(100)) if (run.cancelled) throw new Stopped()
}

async function step(run, doing, done, ms, failed = false) {
  const tool_call_id = randomUUID()
  const add = (text, status) => run.steps.push({ type: 'step', at: new Date().toISOString(), text, status, tool_call_id })
  add(doing, 'running')
  await pause(run, ms)
  add(done, failed ? 'failed' : 'done')
  await pause(run, 700)
}

async function startDesktop(run, session) {
  const words = run.message.toLowerCase()
  move(run, 'starting_desktop', session.lost ? 'The desktop was lost. Starting a new one' : null)
  session.lost = false
  if (!session.desktop) {
    await pause(run, words.includes('slow') ? 30_000 : 5000)
    session.desktop = { id: `sb-${randomUUID().slice(0, 8)}`, bornAt: Date.now(), query: run.message.slice(0, 60) }
    await pause(run, 1000)
  }
  // Each search types its own query again.
  session.desktop.bornAt = Date.now()
  session.desktop.query = run.message.replace(/[^\x20-\x7e]/g, '').slice(0, 60)
  move(run, 'searching')
}

function endDesktop(session) {
  const gone = session.desktop
  session.desktop = null
  for (const s of sockets) if (s.desktop === gone) s.ws.terminate()
}

async function work(run, session) {
  const words = run.message.toLowerCase()
  try {
    await pause(run, 800)
    await startDesktop(run, session)
    await step(run, 'Looking at the screen', 'Looked at the screen', 1200)
    await step(run, 'Opening the flight site', 'Opened the flight site', 1600)
    await step(run, 'Typing the route', 'Typed the route', 3000)
    if (words.includes('lost')) {
      endDesktop(session)
      session.lost = true
      await pause(run, 1500)
      await startDesktop(run, session)
      await step(run, 'Opening the flight site', 'Opened the flight site', 1600)
      await step(run, 'Typing the route', 'Typed the route', 3000)
    }
    await step(run, 'Closing a cookie banner', "Couldn't find the cookie banner", 900, true)
    await step(run, 'Waiting for results', 'Results loaded', 2400)
    if (words.includes('fail')) return finish(run, 'failed', { error: 'The flight site asked for a CAPTCHA, so the search stopped.' })
    await step(run, 'Comparing 5 flights', 'Compared 5 flights', 2600)
    if (words.includes('empty')) return finish(run, 'done', { summary: 'No flights match those dates. Try a day either side.' })
    finish(run, 'done', {
      summary: 'The cheapest is Skylark Air at 07:45 for $84, direct. Leaving later costs $13 to $42 more.',
      flights: [
        { airline: 'Skylark Air', departure: '07:45', arrival: '10:30', stops: 0, price: '$84', link: 'https://flights.example/a1' },
        { airline: 'Northwind Airways', departure: '09:20', arrival: '12:05', stops: 0, price: '$97', link: 'https://flights.example/b2' },
        { airline: 'Meridian', departure: '22:10', arrival: '07:55+1', stops: 1, price: '$103', link: null },
        { airline: 'Atlantica', departure: '13:35', arrival: '16:20', stops: 0, price: '$118', link: 'javascript:alert(1)' },
        { airline: 'Skylark Air', departure: '18:50', arrival: '21:35', stops: 0, price: '$126', link: 'https://flights.example/c3' },
      ],
    })
  } catch (e) {
    if (!(e instanceof Stopped)) throw e
    finish(run, 'cancelled')
  }
}

// --- HTTP -------------------------------------------------------------------------------------

function send(res, status, body, headers = {}) {
  res.writeHead(status, { 'content-type': 'application/json', ...headers })
  res.end(body === undefined ? undefined : JSON.stringify(body))
}

async function body(req) {
  let raw = ''
  for await (const chunk of req) raw += chunk
  return raw ? JSON.parse(raw) : {}
}

function events(req, res, run, url) {
  const from = req.headers['last-event-id'] || url.searchParams.get('last_event_id') || '0-0'
  let [s, p] = from.split('-').map(Number)
  res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-store', 'x-accel-buffering': 'no' })
  res.write(': ping\n\n')
  const opened = Date.now()
  const tick = () => {
    while (s < run.states.length || p < run.steps.length) {
      const a = run.states[s]
      const b = run.steps[p]
      const event = !b || (a && a.at <= b.at) ? (s++, a) : (p++, b)
      res.write(`event: ${event.type}\nid: ${s}-${p}\ndata: ${JSON.stringify(event)}\n\n`)
    }
    if (FINAL.has(run.state) || Date.now() - opened > SSE_MS) res.end()
  }
  const timer = setInterval(tick, 250)
  res.on('close', () => clearInterval(timer))
  tick()
}

const server = createServer(async (req, res) => {
  const url = new URL(req.url, 'http://mock')
  const at = url.pathname.split('/').filter(Boolean) // api, sessions, sid, …
  const route = `${req.method} ${at[1]}${at[3] ? `/${at[3]}` : at[2] ? '/:id' : ''}`
  try {
    const user = /mock_user=([\w-]+)/.exec(req.headers.cookie || '')?.[1]
    const signedIn = !KEY || users.has(user)
    if (route === 'POST auth') {
      if (KEY && (await body(req)).key !== KEY) return send(res, 401, { detail: 'Wrong access key' })
      const id = randomUUID()
      users.add(id)
      return send(res, 204, undefined, { 'set-cookie': `mock_user=${id}; HttpOnly; SameSite=Strict; Path=/` })
    }
    if (route === 'GET me') return send(res, 200, { authenticated: signedIn })
    if (!signedIn) return send(res, 401, { detail: 'Not signed in' })

    if (at[1] === '_mock' && at[2] === 'drop') {
      if (url.searchParams.get('gone')) for (const s of sessions.values()) endDesktop(s)
      for (const s of sockets) s.ws.terminate()
      return send(res, 204)
    }
    if (route === 'POST sessions') {
      if (sessions.size >= LIMIT) return send(res, 429, { detail: "You've reached the limit of open chats. Close one to start another." })
      const id = randomUUID()
      sessions.set(id, { id, runs: [], desktop: null, lost: false, queue: Promise.resolve() })
      return send(res, 201, { session_id: id })
    }
    if (at[1] === 'sessions') {
      const session = sessions.get(at[2])
      if (!session) return send(res, 404, { detail: 'Session not found' })
      if (route === 'GET sessions/:id')
        return send(res, 200, {
          session_id: session.id,
          runs: session.runs.map((r) => ({ run_id: r.id, message: r.message, state: r.state, created_at: r.created_at, result: r.result })),
        })
      if (route === 'DELETE sessions/:id') {
        for (const r of session.runs) r.cancelled = true
        endDesktop(session)
        sessions.delete(session.id)
        return send(res, 204)
      }
      if (route === 'POST sessions/warm') return send(res, 202, {})
      if (route === 'POST sessions/runs') {
        const { run_id, message } = await body(req)
        if (!runs.has(run_id)) {
          const run = { id: run_id, message, created_at: new Date().toISOString(), states: [], steps: [], result: null, cancelled: false }
          move(run, 'queued')
          runs.set(run_id, run)
          session.runs.push(run)
          session.queue = session.queue.then(() => work(run, session)).catch(console.error)
        }
        return send(res, 202, { run_id, state: runs.get(run_id).state })
      }
      if (route === 'GET sessions/desktop') {
        const headers = { 'cache-control': 'no-store' }
        if (!session.desktop) return send(res, 200, { status: 'none' }, headers)
        const token = randomUUID()
        tokens.set(token, session.desktop)
        setTimeout(() => tokens.delete(token), 30_000)
        return send(res, 200, { status: 'ready', ws_url: `ws://127.0.0.1:${PORT}/?_modal_connect_token=${token}`, sandbox_id: session.desktop.id }, headers)
      }
    }
    if (at[1] === 'runs') {
      const run = runs.get(at[2])
      if (!run) return send(res, 404, { detail: 'Run not found' })
      if (route === 'GET runs/events') return events(req, res, run, url)
      if (route === 'POST runs/cancel') {
        run.cancelled = true
        return send(res, 202, {})
      }
    }
    send(res, 404, { detail: 'Not found' })
  } catch (e) {
    console.error(e)
    send(res, 500, { detail: 'The mock server failed' })
  }
})

const wss = new WebSocketServer({ server, handleProtocols: (offered) => (offered.has('binary') ? 'binary' : false) })
wss.on('connection', (ws, req) => {
  const token = new URL(req.url, 'http://mock').searchParams.get('_modal_connect_token')
  const desktop = tokens.get(token)
  tokens.delete(token)
  if (!desktop) return ws.close(1008)
  const entry = { ws, desktop }
  sockets.add(entry)
  ws.on('close', () => sockets.delete(entry))
  ws.on('error', () => {})
  serveDesktop(ws, desktop)
})

server.listen(PORT, '127.0.0.1', () => console.log(`Mock API on http://127.0.0.1:${PORT}`))
