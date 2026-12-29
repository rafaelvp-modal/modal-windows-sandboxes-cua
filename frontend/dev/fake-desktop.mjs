// A small RFB 3.8 server that paints an animated, desktop-looking screen. It exists so the real
// noVNC client can be developed without a Windows Sandbox.
const W = 1280
const H = 720

// 5x7 font, ASCII 32-126, five column bytes per glyph, lowest bit at the top.
const FONT = Buffer.from(
  '0000000000' + '00005f0000' + '0007000700' + '147f147f14' + '242a7f2a12' + '2313086462' + '3649552250' + '0005030000' +
  '001c224100' + '0041221c00' + '14083e0814' + '08083e0808' + '0050300000' + '0808080808' + '0060600000' + '2010080402' +
  '3e5149453e' + '00427f4000' + '4261514946' + '2141454b31' + '1814127f10' + '2745454539' + '3c4a494930' + '0171090503' +
  '3649494936' + '064949291e' + '0036360000' + '0056360000' + '0814224100' + '1414141414' + '0041221408' + '0201510906' +
  '324979413e' + '7e1111117e' + '7f49494936' + '3e41414122' + '7f4141221c' + '7f49494941' + '7f09090901' + '3e4149497a' +
  '7f0808087f' + '00417f4100' + '2040413f01' + '7f08142241' + '7f40404040' + '7f020c027f' + '7f0408107f' + '3e4141413e' +
  '7f09090906' + '3e4151215e' + '7f09192946' + '4649494931' + '01017f0101' + '3f4040403f' + '1f2040201f' + '3f4038403f' +
  '6314081463' + '0708700807' + '6151494543' + '007f414100' + '0204081020' + '0041417f00' + '0402010204' + '4040404040' +
  '0001020400' + '2054545478' + '7f48444438' + '3844444420' + '384444487f' + '3854545418' + '087e090102' + '0c5252523e' +
  '7f08040478' + '00447d4000' + '2040443d00' + '7f10284400' + '00417f4000' + '7c04180478' + '7c08040478' + '3844444438' +
  '7c14141408' + '081414187c' + '7c08040408' + '4854545420' + '043f444020' + '3c4040207c' + '1c2040201c' + '3c4030403c' +
  '4428102844' + '0c5050503c' + '4464544c44' + '0008364100' + '00007f0000' + '0041360800' + '1008081008',
  'hex',
)

const FLIGHTS = [
  ['Skylark Air', '07:45 - 10:30', 'Direct', '$84'],
  ['Northwind', '09:20 - 12:05', 'Direct', '$97'],
  ['Meridian', '22:10 - 07:55', '1 stop', '$103'],
  ['Atlantica', '13:35 - 16:20', 'Direct', '$118'],
  ['Skylark Air', '18:50 - 21:35', 'Direct', '$126'],
]

class Screen {
  px = new Uint32Array(W * H) // little endian 0x00BBGGRR
  rect(x, y, w, h, rgb) {
    const c = ((rgb & 255) << 16) | (rgb & 0xff00) | (rgb >> 16)
    const x1 = Math.min(W, Math.round(x + w))
    for (let j = Math.max(0, Math.round(y)); j < Math.min(H, Math.round(y + h)); j++) this.px.fill(c, j * W + Math.max(0, Math.round(x)), j * W + x1)
  }
  frame(x, y, w, h, fill, line) {
    this.rect(x, y, w, h, line)
    this.rect(x + 1, y + 1, w - 2, h - 2, fill)
  }
  text(x, y, str, rgb, scale = 2) {
    for (const ch of str) {
      const at = (ch.charCodeAt(0) - 32) * 5
      for (let c = 0; c < 5; c++)
        for (let r = 0; r < 7; r++) if ((FONT[at + c] >> r) & 1) this.rect(x + c * scale, y + r * scale, scale, scale, rgb)
      x += 6 * scale
    }
  }
  cursor(x, y) {
    for (let i = 0; i < 18; i++) {
      this.rect(x, y + i, i * 0.65 + 2, 1, 0x000000)
      if (i > 1 && i < 16) this.rect(x + 1, y + i, i * 0.65 - 0.5, 1, 0xffffff)
    }
  }
}

/** Draws the browser at time t (seconds since the desktop appeared). */
function draw(s, t, query) {
  s.rect(0, 0, W, H, 0x2b5f8f)
  s.rect(0, 0, W, 34, 0xe3e6ea) // tabs
  s.rect(12, 6, 260, 28, 0xffffff)
  s.text(24, 14, 'Flight search', 0x333333)
  for (const [i, g] of ['-', 'o', 'x'].entries()) s.text(1150 + i * 44, 11, g, 0x444444)
  s.rect(0, 34, W, 40, 0xffffff)
  s.text(16, 48, '<  >', 0x777777)
  s.frame(90, 40, 1080, 28, 0xf3f4f6, 0xd8dbe0)
  s.text(104, 48, t < 1.5 ? 'about:blank' : 'https://flights.example/search', 0x444444)
  s.rect(0, 74, W, 606, 0xf7f8fa)

  if (t > 1.5) {
    s.text(120, 112, 'Find a flight', 0x1c2430, 4)
    s.frame(120, 170, 1040, 64, 0xffffff, 0xcfd4db)
    const typed = query.slice(0, Math.max(0, Math.floor((t - 3) * 9)))
    s.text(140, 194, typed || 'Where to?', typed ? 0x222222 : 0x8a919c)
    if (typed.length < query.length && Math.floor(t * 3) % 2) s.rect(140 + typed.length * 12, 190, 2, 22, 0x1b6ef3)
    s.rect(1030, 180, 120, 44, 0x1b6ef3)
    s.text(1054, 195, 'Search', 0xffffff)
  }
  const searched = 3 + query.length / 9 + 1.2
  if (t > searched && t < searched + 1.5) {
    s.rect(120, 262, 1040, 6, 0xe1e5ea)
    s.rect(120 + ((t - searched) * 700) % 840, 262, 200, 6, 0x1b6ef3)
  }
  if (t >= searched + 1.5) {
    const pick = Math.floor((t - searched - 1.5) / 1.4) % FLIGHTS.length
    FLIGHTS.forEach(([name, times, stops, price], i) => {
      const y = 262 + i * 80
      s.frame(120, y, 1040, 68, i === pick ? 0xeaf2ff : 0xffffff, i === pick ? 0x1b6ef3 : 0xdde1e7)
      s.rect(140, y + 20, 28, 28, [0x4f78c7, 0xb46612, 0x3b7423, 0x9c35c1, 0x4f78c7][i])
      s.text(188, y + 27, name, 0x222222)
      s.text(440, y + 27, times, 0x222222)
      s.text(760, y + 27, stops, 0x5b6470)
      s.text(1020, y + 24, price, 0x14532d, 3)
    })
    const y = 262 + pick * 80 + 40
    s.cursor(980 + Math.sin(t * 2) * 30, y)
  } else if (t > searched - 1) s.cursor(1088, 206)
  else s.cursor(300 + Math.sin(t) * 160, 330 + Math.cos(t * 1.3) * 60)

  s.rect(0, 680, W, 40, 0xe9edf2) // taskbar
  for (let i = 0; i < 4; i++) s.rect(596 + (i % 2) * 11, 690 + Math.floor(i / 2) * 11, 9, 9, 0x0a72d8)
  s.rect(634, 690, 20, 20, 0xf2b63c)
  s.rect(666, 690, 20, 20, 0x2aa7c9)
  s.rect(670, 714, 12, 2, 0x0a72d8)
  s.text(1180, 693, new Date().toTimeString().slice(0, 8), 0x333333, 1)
  s.text(1180, 705, new Date().toISOString().slice(0, 10), 0x333333, 1)
}

/** Speaks RFB on an open `ws` socket. `bornAt` is when the desktop appeared, `query` what gets typed. */
export function serveDesktop(ws, { bornAt, query }) {
  const screen = new Screen()
  const openedAt = Date.now()
  let buf = Buffer.alloc(0)
  let stage = 'version'
  let wanted = null
  let previous = null
  const send = (b) => ws.readyState === 1 && ws.send(b)

  send(Buffer.from('RFB 003.008\n'))

  const lengths = { 0: () => 20, 2: (b) => (b.length < 4 ? 4 : 4 + b.readUInt16BE(2) * 4), 3: () => 10, 4: () => 8, 5: () => 6, 6: (b) => (b.length < 8 ? 8 : 8 + b.readUInt32BE(4)) }
  const take = (n) => {
    if (buf.length < n) return null
    const out = buf.subarray(0, n)
    buf = buf.subarray(n)
    return out
  }

  ws.on('message', (data) => {
    buf = Buffer.concat([buf, data])
    for (;;) {
      if (stage === 'version') {
        if (!take(12)) return
        send(Buffer.from([1, 1])) // one security type: None
        stage = 'security'
      } else if (stage === 'security') {
        if (!take(1)) return
        send(Buffer.alloc(4))
        stage = 'init'
      } else if (stage === 'init') {
        if (!take(1)) return
        const name = Buffer.from('Fake desktop')
        const head = Buffer.alloc(24)
        head.writeUInt16BE(W, 0)
        head.writeUInt16BE(H, 2)
        head.set([32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 0, 8, 16], 4)
        head.writeUInt32BE(name.length, 20)
        send(Buffer.concat([head, name]))
        stage = 'running'
      } else {
        if (!buf.length) return
        const length = lengths[buf[0]]
        if (!length) return ws.close()
        const msg = take(length(buf))
        if (!msg) return
        if (msg[0] === 3) wanted = { full: msg[1] === 0 || wanted?.full }
        if (msg[0] === 4 || msg[0] === 5) console.warn('[mock] a view-only client sent input')
      }
    }
  })

  const timer = setInterval(() => {
    if (!wanted || ws.bufferedAmount > 4e6) return
    const black = Date.now() - openedAt < 1000 // like the real one, it starts out black
    if (black) screen.px.fill(0)
    else draw(screen, (Date.now() - bornAt) / 1000, query)

    // Send only the band of rows that changed.
    let top = 0
    let bottom = H
    if (previous && !wanted.full) {
      const same = (y) => Buffer.compare(rowOf(screen.px, y), rowOf(previous, y)) === 0
      while (top < H && same(top)) top++
      while (bottom > top && same(bottom - 1)) bottom--
      if (top === bottom) return
    }
    const head = Buffer.alloc(16)
    head.writeUInt16BE(1, 2)
    head.writeUInt16BE(top, 6)
    head.writeUInt16BE(W, 8)
    head.writeUInt16BE(bottom - top, 10) // encoding 0: raw
    send(Buffer.concat([head, Buffer.from(screen.px.buffer, top * W * 4, (bottom - top) * W * 4)]))
    previous = screen.px.slice()
    wanted = null
  }, 100)
  ws.on('close', () => clearInterval(timer))
}

const rowOf = (px, y) => Buffer.from(px.buffer, px.byteOffset + y * W * 4, W * 4)
