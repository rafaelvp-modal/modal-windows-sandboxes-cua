import { useCallback, useEffect, useState } from 'react'
import { api, ApiError } from './api'
import { AccessKey } from './components/AccessKey'
import { Workspace } from './components/Workspace'

type Auth = 'checking' | 'yes' | 'no' | 'unreachable'

export function App({ inviteKey }: { inviteKey: string | null }) {
  const [auth, setAuth] = useState<Auth>('checking')
  const [error, setError] = useState<string | null>(null)

  const check = useCallback(async (key: string | null) => {
    setAuth('checking')
    try {
      if (key) {
        try {
          await api.auth(key)
        } catch (e) {
          if (!(e instanceof ApiError) || e.status !== 401) throw e
          setError("That invite link doesn't work any more. Enter an access key instead.")
        }
      }
      setAuth((await api.me()).authenticated ? 'yes' : 'no')
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) setAuth('no')
      else setAuth('unreachable')
    }
  }, [])

  useEffect(() => void check(inviteKey), [check, inviteKey])

  const onUnauthorized = useCallback(() => {
    setError('Your access has expired. Enter the key again.')
    setAuth('no')
  }, [])

  if (auth === 'checking') return <main className="gate" aria-busy="true" />
  if (auth === 'unreachable')
    return (
      <main className="gate">
        <div className="gate-card">
          <h1>Can't reach the server</h1>
          <p>It may be starting up. Give it a few seconds.</p>
          <button className="btn btn-accent" onClick={() => void check(inviteKey)}>
            Try again
          </button>
        </div>
      </main>
    )
  if (auth === 'no')
    return (
      <AccessKey
        notice={error}
        onDone={() => {
          setError(null)
          setAuth('yes')
        }}
      />
    )
  return <Workspace onUnauthorized={onUnauthorized} />
}
