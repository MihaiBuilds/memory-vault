import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ApiError, api } from '../api'

const PAGE_SIZE = 20
// How long the second click of a two-step forget stays armed.
const CONFIRM_MS = 10_000

export default function BrowsePage() {
  const qc = useQueryClient()
  const [space, setSpace] = useState('')
  const [sort, setSort] = useState<'recent' | 'importance'>('recent')
  const [offset, setOffset] = useState(0)
  const [confirmId, setConfirmId] = useState<string | null>(null)

  // The entity filter lives in the URL rather than in state: it arrives as a
  // link from a graph node, so it has to survive a navigation and be
  // shareable. The other filters stay local — nothing links to them.
  const [searchParams, setSearchParams] = useSearchParams()
  const entityId = searchParams.get('entity_id') ?? ''
  const entityName = searchParams.get('entity_name') ?? ''

  const clearEntityFilter = () => {
    const next = new URLSearchParams(searchParams)
    next.delete('entity_id')
    next.delete('entity_name')
    setSearchParams(next, { replace: true })
  }

  const spacesQuery = useQuery({
    queryKey: ['spaces'],
    queryFn: () => api.listSpaces(),
  })

  const chunksKey = ['chunks', { space, sort, offset, entityId }] as const
  const chunksQuery = useQuery({
    queryKey: chunksKey,
    queryFn: () =>
      api.listChunks({
        space: space || undefined,
        entity_id: entityId || undefined,
        sort,
        limit: PAGE_SIZE,
        offset,
      }),
    placeholderData: (prev) => prev,
  })

  const forgetMutation = useMutation({
    mutationFn: (chunkId: string) => api.forgetChunk(chunkId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['chunks'] })
      qc.invalidateQueries({ queryKey: ['spaces'] })
      qc.invalidateQueries({ queryKey: ['graph'] })
      setConfirmId(null)
    },
  })

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setOffset(0)
  }, [space, sort, entityId])

  useEffect(() => {
    if (!confirmId) return
    const t = setTimeout(() => setConfirmId(null), CONFIRM_MS)
    return () => clearTimeout(t)
  }, [confirmId])


  function handleForgetClick(chunkId: string) {
    if (confirmId === chunkId) {
      forgetMutation.mutate(chunkId)
    } else {
      setConfirmId(chunkId)
    }
  }

  const data = chunksQuery.data
  const total = data?.total ?? 0
  const page = Math.floor(offset / PAGE_SIZE) + 1
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE))

  useEffect(() => {
    // Forgetting the only memory on the last page leaves the offset past the
    // end. Step back to the new last page instead of showing an empty view.
    if (data && offset > 0 && offset >= data.total) {
      const lastOffset = Math.max(0, (Math.ceil(data.total / PAGE_SIZE) - 1) * PAGE_SIZE)
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setOffset(lastOffset)
    }
  }, [data, offset])

  return (
    <div className="space-y-4">
      {entityId && (
        // Arriving from a graph node, the filter is invisible otherwise — the
        // list would just look mysteriously short. The name comes along in the
        // link so the banner can be shown without a second request.
        <div className="flex items-center justify-between gap-3 rounded-lg border border-accent bg-bg2 px-4 py-2 text-sm">
          <span className="text-text2">
            Memories mentioning{' '}
            <span className="text-text font-medium">{entityName || 'this entity'}</span>
          </span>
          <button
            onClick={clearEntityFilter}
            className="text-xs text-text2 underline hover:text-text"
          >
            Clear
          </button>
        </div>
      )}
      <div className="rounded-lg border border-border bg-bg2 p-4">
        <div className="flex flex-wrap gap-2">
          <select
            value={space}
            onChange={(e) => setSpace(e.target.value)}
            className="bg-bg border border-border rounded-md px-2 py-2 text-sm text-text"
            disabled={spacesQuery.isPending}
            aria-label="Space"
          >
            <option value="">All spaces</option>
            {spacesQuery.data?.spaces.map((s) => (
              <option key={s.name} value={s.name}>
                {s.name} ({s.chunk_count})
              </option>
            ))}
          </select>
          <select
            value={sort}
            onChange={(e) => setSort(e.target.value as 'recent' | 'importance')}
            aria-label="Sort order"
            className="bg-bg border border-border rounded-md px-2 py-2 text-sm text-text"
          >
            <option value="recent">Sort: recent</option>
            <option value="importance">Sort: importance</option>
          </select>
          <div className="flex-1" />
          <span className="text-xs text-text2 self-center">
            {total} chunk{total === 1 ? '' : 's'}
          </span>
        </div>
      </div>

      {chunksQuery.error && (
        <div className="rounded-lg border border-danger bg-bg2 p-4 text-sm text-danger">
          {chunksQuery.error instanceof ApiError
            ? `${chunksQuery.error.status} — ${chunksQuery.error.message}`
            : chunksQuery.error.message}
        </div>
      )}

      {forgetMutation.error && (
        <div className="rounded-lg border border-danger bg-bg2 p-4 text-sm text-danger">
          Forget failed:{' '}
          {forgetMutation.error instanceof ApiError
            ? `${forgetMutation.error.status} — ${forgetMutation.error.message}`
            : forgetMutation.error.message}
        </div>
      )}

      <div className="rounded-lg border border-border bg-bg2 p-4">
        {chunksQuery.isPending && !data ? (
          <p className="text-sm text-text2">Loading…</p>
        ) : !data || data.chunks.length === 0 ? (
          <p className="text-sm text-text2">No chunks in this view.</p>
        ) : (
          <ul className="space-y-2 [overflow-anchor:none]">
            {data.chunks.map((c) => {
              const isConfirming = confirmId === c.chunk_id
              const isForgetting =
                forgetMutation.isPending && forgetMutation.variables === c.chunk_id
              return (
                <li
                  key={c.chunk_id}
                  className="rounded-md border border-border bg-bg p-3"
                >
                  <div className="flex flex-wrap gap-3 text-xs text-text2 mb-1.5 items-center">
                    <span className="px-1.5 py-0.5 rounded-sm bg-bg3">{c.space}</span>
                    <span>importance {c.importance.toFixed(2)}</span>
                    {c.speaker && (
                      <span className="text-purple font-semibold">{c.speaker}</span>
                    )}
                    {c.source && <span>{c.source}</span>}
                    {c.created_at && (
                      <span>{new Date(c.created_at).toLocaleDateString()}</span>
                    )}
                    <div className="flex-1" />
                    <div className="flex flex-col items-end gap-1 max-w-full">
                      <button
                        onClick={() => handleForgetClick(c.chunk_id)}
                        disabled={isForgetting}
                        className={`px-3 py-1 rounded text-xs font-medium border transition-colors ${
                          isConfirming
                            ? 'bg-danger text-white border-danger'
                            : 'bg-transparent text-text2 border-border hover:text-text hover:border-accent'
                        } disabled:opacity-50 disabled:cursor-not-allowed`}
                      >
                        {isForgetting
                          ? 'Forgetting…'
                          : isConfirming
                            ? 'Forget? It is hidden, not erased.'
                            : 'Forget'}
                      </button>
                      {isConfirming && (
                        <p className="text-xs text-text2 text-right max-w-xs">
                          It can be removed for good with{' '}
                          <code className="text-text">memory-vault purge-forgotten</code>, which by
                          default only removes memories forgotten 30 or more days ago.
                        </p>
                      )}
                    </div>
                  </div>
                  <div className="text-sm text-text whitespace-pre-wrap wrap-break-word">
                    {c.content}
                  </div>
                </li>
              )
            })}
          </ul>
        )}

        {totalPages > 1 && (
          <div className="flex items-center justify-between mt-4 pt-3 border-t border-border">
            <button
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
              disabled={offset === 0}
              className="px-3 py-1 rounded-sm text-xs font-medium border border-border text-text2 hover:text-text hover:border-accent disabled:opacity-50 disabled:cursor-not-allowed"
            >
              ← Prev
            </button>
            <span className="text-xs text-text2">
              Page {page} of {totalPages}
            </span>
            <button
              onClick={() => setOffset(offset + PAGE_SIZE)}
              disabled={offset + PAGE_SIZE >= total}
              className="px-3 py-1 rounded-sm text-xs font-medium border border-border text-text2 hover:text-text hover:border-accent disabled:opacity-50 disabled:cursor-not-allowed"
            >
              Next →
            </button>
          </div>
        )}
      </div>
    </div>
  )
}
