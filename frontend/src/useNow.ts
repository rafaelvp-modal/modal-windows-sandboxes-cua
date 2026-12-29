import { useEffect, useState } from 'react'
import { serverNow } from './api'

/** Server time, ticking once a second while `on`. */
export function useNow(on: boolean): number {
  const [now, setNow] = useState(serverNow)
  useEffect(() => {
    if (!on) return
    setNow(serverNow())
    const id = setInterval(() => setNow(serverNow()), 1000)
    return () => clearInterval(id)
  }, [on])
  return now
}
