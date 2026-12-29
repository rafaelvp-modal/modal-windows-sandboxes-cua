import { useState, type FormEvent } from 'react'
import { api, ApiError } from '../api'

export function AccessKey({ notice, onDone }: { notice: string | null; onDone: () => void }) {
  const [key, setKey] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(notice)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (!key.trim() || busy) return
    setBusy(true)
    setError(null)
    try {
      await api.auth(key.trim())
      onDone()
    } catch (err) {
      const e = err as ApiError
      setError(e.status === 401 ? "That key isn't right. Check it and try again." : e.message)
      setBusy(false)
    }
  }

  return (
    <main className="gate">
      <form className="gate-card" onSubmit={submit}>
        <h1>Windows Sandboxes</h1>
        <p>Enter your access key to continue.</p>
        <label htmlFor="access-key">Access key</label>
        <input
          id="access-key"
          className="input mono"
          type="password"
          autoComplete="current-password"
          autoFocus
          value={key}
          onChange={(e) => setKey(e.target.value)}
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? 'access-error' : undefined}
        />
        {error && (
          <p id="access-error" className="error-text" role="alert">
            {error}
          </p>
        )}
        <button className="btn btn-accent" disabled={busy || !key.trim()}>
          {busy ? 'Checking…' : 'Continue'}
        </button>
      </form>
    </main>
  )
}
