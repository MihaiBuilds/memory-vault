import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import {
  canBeSent,
  clearToken,
  forgetRefusedToken,
  getToken,
  setToken,
  wasTokenRefused,
} from '../auth'

const NOT_ACCEPTED = 'This token was not accepted. It may be wrong, expired or revoked.'
// Without an answer in this time the pages are shown.
const LOGIN_CHECK_MS = 4_000

function readStart() {
  const stored = getToken()
  const unusable = stored !== null && !canBeSent(stored)
  return {
    token: unusable ? null : stored,
    unusable,
    refused: unusable || wasTokenRefused(),
  }
}

export default function TokenGate({ children }: { children: ReactNode }) {
  const [start] = useState(readStart)
  const [token, setTokenState] = useState<string | null>(start.token)
  // Null until the server has said whether it wants a token.
  const [tokenNeeded, setTokenNeeded] = useState<boolean | null>(null)
  const [input, setInput] = useState('')
  const [error, setError] = useState<string | null>(start.refused ? NOT_ACCEPTED : null)
  const inputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (start.unusable) clearToken()
    forgetRefusedToken()
  }, [start])

  useEffect(() => {
    if (token) return
    let cancelled = false
    fetch('/api/spaces', { signal: AbortSignal.timeout(LOGIN_CHECK_MS) })
      .then((res) => res.status === 401)
      .catch(() => false)
      .then((needed) => {
        if (!cancelled) setTokenNeeded(needed)
      })
    return () => {
      cancelled = true
    }
  }, [token])

  function handleSubmit(e: FormEvent) {
    e.preventDefault()
    const trimmed = input.trim()
    if (!trimmed) {
      setError('Token is required')
      return
    }
    if (!canBeSent(trimmed)) {
      setError(NOT_ACCEPTED)
      setInput('')
      inputRef.current?.focus()
      return
    }
    setToken(trimmed)
    setTokenState(trimmed)
    setInput('')
    setError(null)
  }

  if (token || tokenNeeded === false) return <>{children}</>
  if (tokenNeeded === null) return null

  return (
    <div className="min-h-screen flex items-center justify-center px-4">
      <form
        onSubmit={handleSubmit}
        className="w-full max-w-md rounded-lg border border-border bg-bg2 p-6"
      >
        <h1 className="text-lg font-semibold text-text mb-2">Memory Vault</h1>
        <p className="text-sm text-text2 mb-5">
          Paste an API token to continue. Create one with{' '}
          <code className="px-1.5 py-0.5 rounded-sm bg-bg3 text-text text-xs">
            memory-vault token create dashboard
          </code>
          .
        </p>
        <input
          ref={inputRef}
          type="password"
          autoFocus
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="mv_..."
          aria-label="API token"
          className="w-full bg-bg border border-border rounded-md px-3 py-2 text-sm text-text outline-hidden focus:border-accent"
        />
        {error && (
          <p role="alert" className="text-xs text-danger mt-2">
            {error}
          </p>
        )}
        <button
          type="submit"
          className="mt-4 w-full bg-accent text-white font-semibold rounded-md px-4 py-2 text-sm hover:opacity-90"
        >
          Continue
        </button>
      </form>
    </div>
  )
}
