import { useEffect, useMemo, useRef, useState } from "react"
import { ArrowLeft, Copy, Database, PencilLine, Search, Trash2 } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { toast } from "@/components/ui/toast"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { TokenDialog } from "@/components/TokenDialog"
import { fetchCorpus } from "@/lib/data"
import { AuthError, dispatchCorpusDelete, dispatchCorpusEdit } from "@/lib/github"
import type { CorpusPayload, CorpusRow } from "@/lib/types"

/** Compact absolute date (the corpus is a reference table, not a live feed). */
function formatDate(iso: string): string {
  if (!iso) return "—"
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return "—"
  return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" })
}

const STORE_LABEL: Record<string, string> = {
  appstore: "App Store",
  playstore: "Play Store",
  manual: "Fed",
}

function stars(rating: number): string {
  const n = Math.max(0, Math.min(5, rating))
  return "★".repeat(n) + "☆".repeat(5 - n)
}

/**
 * Viewer + editor for the RAG corpus (every past review→reply example the AI
 * learns its voice from). Data comes from the public corpus.json snapshot; edit
 * and delete dispatch the token-gated reply-review workflow (action=edit/delete),
 * which re-publishes the snapshot. Local rows update optimistically meanwhile.
 */
export default function CorpusView({ onBack }: { onBack: () => void }) {
  const [data, setData] = useState<CorpusPayload | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [query, setQuery] = useState("")
  const [appFilter, setAppFilter] = useState("")
  const [typeFilter, setTypeFilter] = useState("")

  // Edit dialog state (identity fields stay; text + rating change).
  const [editing, setEditing] = useState<CorpusRow | null>(null)
  const [editReview, setEditReview] = useState("")
  const [editReply, setEditReply] = useState("")
  const [editRating, setEditRating] = useState(5)
  const [saving, setSaving] = useState(false)

  // Delete confirmation state.
  const [deleting, setDeleting] = useState<CorpusRow | null>(null)
  const [deletingBusy, setDeletingBusy] = useState(false)

  // Vector inspector (the full embedding is large; show it on demand).
  const [vectorRow, setVectorRow] = useState<CorpusRow | null>(null)
  const [copied, setCopied] = useState(false)

  // Token gate: a write with no/expired token opens the dialog, then re-runs.
  const [tokenOpen, setTokenOpen] = useState(false)
  const pendingAction = useRef<null | (() => void)>(null)

  useEffect(() => {
    let cancelled = false
    void (async () => {
      setLoading(true)
      setError(null)
      try {
        const payload = await fetchCorpus()
        if (!cancelled) setData(payload)
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err))
      } finally {
        if (!cancelled) setLoading(false)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [])

  const rows = useMemo(() => data?.rows ?? [], [data])
  const apps = useMemo(() => [...new Set(rows.map((r) => r.app).filter(Boolean))].sort(), [rows])
  const types = useMemo(() => [...new Set(rows.map((r) => r.type).filter(Boolean))].sort(), [rows])

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    return rows.filter((row) => {
      if (appFilter && row.app !== appFilter) return false
      if (typeFilter && row.type !== typeFilter) return false
      if (!q) return true
      return (
        row.review.toLowerCase().includes(q) ||
        row.reply.toLowerCase().includes(q) ||
        row.app.toLowerCase().includes(q) ||
        (row.lang ?? "").toLowerCase().includes(q)
      )
    })
  }, [rows, query, appFilter, typeFilter])

  function openEdit(row: CorpusRow) {
    setEditing(row)
    setEditReview(row.review)
    setEditReply(row.reply)
    setEditRating(row.rating)
  }

  async function saveEdit() {
    if (!editing) return
    const review = editReview.trim()
    const reply = editReply.trim()
    if (!review || !reply) return
    const key = editing.key
    setSaving(true)
    try {
      await dispatchCorpusEdit({
        key,
        review,
        reply,
        app: editing.app,
        type: editing.type,
        rating: editRating,
        store: editing.store,
        lang: editing.lang,
        created_at: editing.created_at,  // keep the original date; an edit must not reset it to now
      })
      // Optimistic: the workflow re-publishes corpus.json in ~1 min; show it now.
      // Drop vector/model — the edit re-embeds server-side, so the old embedding
      // no longer matches the new text; clearing it stops the inspector from
      // showing a stale vector until the fresh snapshot reloads.
      setData((prev) =>
        prev
          ? {
              ...prev,
              rows: prev.rows.map((r) =>
                r.key === key
                  ? { ...r, review, reply, rating: editRating, vector: undefined, model: undefined }
                  : r,
              ),
            }
          : prev,
      )
      toast.add({ title: "Saving edit", description: "Re-embedding into the corpus (~1 minute)." })
      setEditing(null)
    } catch (err) {
      if (err instanceof AuthError) {
        pendingAction.current = () => void saveEdit()
        setTokenOpen(true)
      } else {
        toast.add({ title: "Edit failed", description: err instanceof Error ? err.message : String(err) })
      }
    } finally {
      setSaving(false)
    }
  }

  async function confirmDelete() {
    if (!deleting) return
    const key = deleting.key
    setDeletingBusy(true)
    try {
      await dispatchCorpusDelete(deleting.app, key)
      setData((prev) =>
        prev ? { ...prev, count: Math.max(0, prev.count - 1), rows: prev.rows.filter((r) => r.key !== key) } : prev,
      )
      toast.add({ title: "Deleting example", description: "Removing from the corpus (~1 minute)." })
      setDeleting(null)
    } catch (err) {
      if (err instanceof AuthError) {
        pendingAction.current = () => void confirmDelete()
        setTokenOpen(true)
      } else {
        toast.add({ title: "Delete failed", description: err instanceof Error ? err.message : String(err) })
      }
    } finally {
      setDeletingBusy(false)
    }
  }

  return (
    <div className="flex h-svh flex-col bg-slate-50 antialiased">
      {/* Header */}
      <header className="flex flex-wrap items-center gap-4 border-b border-slate-200 bg-white px-4 py-4 md:px-8">
        <Button
          variant="outline"
          size="sm"
          className="inline-flex items-center gap-1.5 border-slate-200 text-slate-700 hover:bg-slate-50"
          onClick={onBack}
        >
          <ArrowLeft className="size-4" /> Back to reviews
        </Button>
        <div className="flex items-center gap-2">
          <Database className="size-5 text-indigo-600" />
          <h1 className="text-lg font-bold tracking-tight text-slate-900">RAG corpus</h1>
        </div>
        <span className="text-xs font-medium text-slate-400">
          {data ? `${data.count} example${data.count === 1 ? "" : "s"}` : ""}
        </span>
      </header>

      {/* Filters */}
      <div className="flex flex-wrap items-center gap-3 border-b border-slate-100 bg-white px-4 py-3 md:px-8">
        <div className="relative min-w-56 flex-1">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-slate-400" />
          <Input
            className="bg-white pl-8"
            placeholder="Search reviews, replies, app, language…"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </div>
        <select
          className="rounded-md border border-slate-200 bg-white px-2 py-1.5 text-sm text-slate-700"
          value={appFilter}
          onChange={(event) => setAppFilter(event.target.value)}
          aria-label="Filter by app"
        >
          <option value="">All apps</option>
          {apps.map((app) => (
            <option key={app} value={app}>
              {app}
            </option>
          ))}
        </select>
        <select
          className="rounded-md border border-slate-200 bg-white px-2 py-1.5 text-sm text-slate-700"
          value={typeFilter}
          onChange={(event) => setTypeFilter(event.target.value)}
          aria-label="Filter by type"
        >
          <option value="">All types</option>
          {types.map((type) => (
            <option key={type} value={type}>
              {type}
            </option>
          ))}
        </select>
      </div>

      {/* Table */}
      <main className="flex-1 overflow-auto px-4 py-4 md:px-8">
        {loading && <p className="p-4 text-sm text-slate-400">Loading corpus…</p>}
        {!loading && error && <p className="p-4 text-sm text-red-500">{error}</p>}
        {!loading && !error && rows.length === 0 && (
          <p className="p-4 text-sm text-slate-400">
            The corpus is empty — feed examples or reply to reviews to seed it.
          </p>
        )}
        {!loading && !error && rows.length > 0 && (
          <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm">
            <table className="w-full border-collapse text-sm">
              <thead className="sticky top-0 bg-slate-50 text-left text-xs font-semibold uppercase tracking-wide text-slate-500">
                <tr>
                  <th className="px-3 py-2.5">App</th>
                  <th className="px-3 py-2.5">Store</th>
                  <th className="px-3 py-2.5">Rating</th>
                  <th className="px-3 py-2.5">Lang</th>
                  <th className="px-3 py-2.5">Review</th>
                  <th className="px-3 py-2.5">Reply</th>
                  <th className="px-3 py-2.5 whitespace-nowrap">Vector</th>
                  <th className="px-3 py-2.5 whitespace-nowrap">Added</th>
                  <th className="px-3 py-2.5 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {filtered.map((row: CorpusRow) => (
                  <tr key={row.key} className="align-top hover:bg-slate-50">
                    <td className="px-3 py-2.5 font-mono text-xs text-slate-600">{row.app}</td>
                    <td className="px-3 py-2.5 whitespace-nowrap text-xs text-slate-500">
                      {STORE_LABEL[row.store] ?? row.store}
                    </td>
                    <td className="px-3 py-2.5 whitespace-nowrap text-amber-500">{stars(row.rating)}</td>
                    <td className="px-3 py-2.5 font-mono text-xs uppercase text-slate-500">{row.lang || "—"}</td>
                    <td className="max-w-xs px-3 py-2.5 text-slate-700">
                      <p className="line-clamp-4 whitespace-pre-wrap">{row.review}</p>
                    </td>
                    <td className="max-w-xs px-3 py-2.5 text-slate-700">
                      <p className="line-clamp-4 whitespace-pre-wrap">{row.reply}</p>
                    </td>
                    <td className="px-3 py-2.5 whitespace-nowrap">
                      {row.vector && row.vector.length > 0 ? (
                        <button
                          type="button"
                          onClick={() => {
                            setCopied(false)
                            setVectorRow(row)
                          }}
                          className="rounded bg-indigo-50 px-2 py-1 font-mono text-[11px] font-semibold text-indigo-600 hover:bg-indigo-100"
                          title="Inspect the embedding vector"
                        >
                          {row.vector.length}d ▸
                        </button>
                      ) : (
                        <span className="text-xs text-slate-300">—</span>
                      )}
                    </td>
                    <td className="px-3 py-2.5 whitespace-nowrap text-xs text-slate-400">{formatDate(row.created_at)}</td>
                    <td className="px-3 py-2.5">
                      <div className="flex items-center justify-end gap-1">
                        <Button
                          variant="outline"
                          size="sm"
                          className="inline-flex items-center gap-1 border-slate-200 px-2 text-xs text-slate-700 hover:bg-slate-50"
                          onClick={() => openEdit(row)}
                          title="Edit this example"
                        >
                          <PencilLine className="size-3.5" />
                        </Button>
                        <Button
                          variant="outline"
                          size="sm"
                          className="inline-flex items-center gap-1 border-red-200 px-2 text-xs text-red-600 hover:bg-red-50"
                          onClick={() => setDeleting(row)}
                          title="Delete this example"
                        >
                          <Trash2 className="size-3.5" />
                        </Button>
                      </div>
                    </td>
                  </tr>
                ))}
                {filtered.length === 0 && (
                  <tr>
                    <td colSpan={9} className="px-3 py-6 text-center text-sm text-slate-400">
                      No examples match your filters.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        )}
      </main>

      {/* Edit dialog */}
      <Dialog open={editing !== null} onOpenChange={(open) => !open && setEditing(null)}>
        <DialogContent className="sm:max-w-lg border-slate-200 bg-white text-slate-900 shadow-xl">
          <DialogHeader>
            <DialogTitle>Edit corpus example</DialogTitle>
            <DialogDescription>
              Editing the review text re-embeds the row. {editing ? `${editing.app} · ${editing.type}` : ""}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div>
              <label className="text-xs font-medium text-slate-500">Review</label>
              <Textarea className="mt-1 bg-white" rows={3} value={editReview} onChange={(e) => setEditReview(e.target.value)} />
            </div>
            <div>
              <label className="text-xs font-medium text-slate-500">Reply (our voice)</label>
              <Textarea className="mt-1 bg-white" rows={4} value={editReply} onChange={(e) => setEditReply(e.target.value)} />
            </div>
            <div className="flex items-center gap-1">
              <span className="mr-2 text-xs font-medium text-slate-500">Rating</span>
              {[1, 2, 3, 4, 5].map((n) => (
                <button
                  key={n}
                  type="button"
                  onClick={() => setEditRating(n)}
                  className={`flex size-7 items-center justify-center rounded ${
                    editRating >= n ? "text-amber-400" : "text-slate-300"
                  }`}
                  aria-label={`${n} star${n === 1 ? "" : "s"}`}
                >
                  ★
                </button>
              ))}
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditing(null)}>
              Cancel
            </Button>
            <Button
              className="bg-indigo-600 text-white hover:bg-indigo-700"
              disabled={saving || !editReview.trim() || !editReply.trim()}
              onClick={() => void saveEdit()}
            >
              {saving ? "Saving…" : "Save"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete confirmation */}
      <Dialog open={deleting !== null} onOpenChange={(open) => !open && setDeleting(null)}>
        <DialogContent className="sm:max-w-md border-slate-200 bg-white text-slate-900 shadow-xl">
          <DialogHeader>
            <DialogTitle>Delete this example?</DialogTitle>
            <DialogDescription>
              This removes one review→reply pair from the corpus. It stops influencing future suggestions. This cannot be
              undone (you can feed it again).
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeleting(null)}>
              Cancel
            </Button>
            <Button
              className="bg-red-600 text-white hover:bg-red-700"
              disabled={deletingBusy}
              onClick={() => void confirmDelete()}
            >
              {deletingBusy ? "Deleting…" : "Delete"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Vector inspector */}
      <Dialog open={vectorRow !== null} onOpenChange={(open) => !open && setVectorRow(null)}>
        <DialogContent className="sm:max-w-lg border-slate-200 bg-white text-slate-900 shadow-xl">
          <DialogHeader>
            <DialogTitle>Embedding vector</DialogTitle>
            <DialogDescription>
              {vectorRow
                ? `${vectorRow.model || "embedding"} · ${vectorRow.vector?.length ?? 0} dimensions · key ${vectorRow.key}`
                : ""}
            </DialogDescription>
          </DialogHeader>
          <pre className="max-h-72 overflow-auto rounded-md bg-slate-900 p-3 font-mono text-xs leading-relaxed text-slate-100">
            {vectorRow?.vector ? `[${vectorRow.vector.join(", ")}]` : ""}
          </pre>
          <DialogFooter>
            <Button
              variant="outline"
              className="inline-flex items-center gap-1.5"
              onClick={() => {
                if (vectorRow?.vector) {
                  void navigator.clipboard?.writeText(JSON.stringify(vectorRow.vector))
                  setCopied(true)
                }
              }}
            >
              <Copy className="size-4" /> {copied ? "Copied" : "Copy JSON"}
            </Button>
            <Button className="bg-indigo-600 text-white hover:bg-indigo-700" onClick={() => setVectorRow(null)}>
              Close
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <TokenDialog
        open={tokenOpen}
        onOpenChange={setTokenOpen}
        notice="Enter a token to edit or delete corpus examples."
        onSuccess={() => {
          const run = pendingAction.current
          pendingAction.current = null
          run?.()
        }}
      />
    </div>
  )
}
