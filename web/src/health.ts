import { useQuery } from '@tanstack/react-query'
import type { HealthResponse } from './api'

const POLL_MS = 10_000
const TIMEOUT_MS = 5_000

/** The health answer, or null when the API gives none. */
async function fetchHealth(): Promise<HealthResponse | null> {
  try {
    const res = await fetch('/api/health', { signal: AbortSignal.timeout(TIMEOUT_MS) })
    // A 503 is an answer too: it says that the database is not reachable.
    const body = (await res.json()) as HealthResponse
    return typeof body.database === 'string' ? body : null
  } catch {
    return null
  }
}

/** One health check, shared by the banner and the Stats page. */
export function useHealth() {
  return useQuery({
    queryKey: ['health'],
    queryFn: fetchHealth,
    refetchInterval: POLL_MS,
    refetchIntervalInBackground: true,
    staleTime: 0,
    retry: false,
    // The server may be on this machine, so "offline" says nothing about it.
    networkMode: 'always',
  })
}
