import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Send, Sparkles, PencilLine, Check, RotateCcw, X, Database, Eye, Plus } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { toast } from "@/components/ui/toast"
import { fetchIndex, fetchReviews } from "@/lib/data"
import {
  AuthError,
  dispatchFeed,
  dispatchReply,
  dispatchReplyAll,
  getToken,
  isValidToken,
  saveToken,
  verifyToken,
  type FeedRecord,
} from "@/lib/github"
import type { AppSummary, Review, ReviewPayload } from "@/lib/types"

// Store reply length caps. Google Play rejects replies over ~350 chars (hard
// API limit, backend truncates too). Apple has no documented API length limit;
// the ~5970 figure is the App Store Connect UI cap — used as a generous guard.
const REPLY_LIMIT: Record<Review["platform"], number> = {
  playstore: 350,
  appstore: 5970,
}
const REPO_NAME = `${import.meta.env.VITE_GITHUB_OWNER || "Lascade-Co"}/${
  import.meta.env.VITE_GITHUB_REPO || "store-reviews"
}`

// App-scoped so the session-global drafts/dispatched maps never collide across
// apps. Store review ids are effectively globally unique already, but folding in
// the appcode makes the maps correct by construction regardless.
function reviewKey(appCode: string, review: Review): string {
  return `${appCode}:${review.platform}-${review.review_id}`
}

function appCodeFromUrl(): string {
  return new URLSearchParams(window.location.search).get("app")?.trim() ?? ""
}

// Reflect the selected app in the URL (?app=<code>) without a navigation, so a
// reload or a shared link reopens the same app. Back-compatible with the old
// per-app Slack links.
function syncUrl(appCode: string) {
  const url = new URL(window.location.href)
  if (appCode) url.searchParams.set("app", appCode)
  else url.searchParams.delete("app")
  window.history.replaceState(null, "", url)
}

// The left-rail badge counts reviews still needing a human (auto-replied ones
// are informational), so it matches "what's waiting for me" in this app.
function pendingOf(payload: ReviewPayload): number {
  return payload.reviews.filter((review) => !review.auto_replied).length
}

function relativeTime(iso: string | null): string {
  if (!iso) return "unknown"
  const then = new Date(iso).getTime()
  if (isNaN(then)) return "unknown"
  const minutes = Math.max(0, Math.round((Date.now() - then) / 60000))
  if (minutes < 1) return "just now"
  if (minutes < 60) return `${minutes} min ago`
  const hours = Math.round(minutes / 60)
  if (hours < 24) return `${hours} hour${hours === 1 ? "" : "s"} ago`
  const days = Math.round(hours / 24)
  return `${days} day${days === 1 ? "" : "s"} ago`
}

function formatDate(iso: string | null): string {
  if (!iso) return "—"
  const date = new Date(iso)
  return isNaN(date.getTime())
    ? "—"
    : date.toLocaleString(undefined, {
        month: "short",
        day: "numeric",
        year: "numeric",
        hour: "numeric",
        minute: "2-digit",
      })
}

const STAR_PATH =
  "M12 2l2.9 6.3 6.9.7-5.1 4.6 1.4 6.8L12 17.8 5.9 20.4l1.4-6.8L2.2 9l6.9-.7L12 2z"

function Star({ filled }: { filled: boolean }) {
  return (
    <svg viewBox="0 0 24 24" className="size-4" aria-hidden>
      <path
        d={STAR_PATH}
        fill={filled ? "#FBBF24" : "#9B9B9B"}
        stroke={filled ? "#FBBF24" : "#E2E8F0"}
        strokeWidth={filled ? 0 : 2}
        strokeLinejoin="round"
      />
    </svg>
  )
}

function Stars({ rating }: { rating: number }) {
  const filled = Math.max(0, Math.min(5, rating))
  return (
    <span className="flex items-center gap-0.5">
      {Array.from({ length: 5 }, (_, index) => (
        <Star key={index} filled={index < filled} />
      ))}
    </span>
  )
}

function AppleLogo() {
  return (
    <svg viewBox="0 0 384 512" className="size-4 fill-black" aria-hidden>
      <path d="M318.7 268.7c-.2-36.7 16.4-64.4 50-84.8-18.8-26.9-47.2-41.7-84.7-44.6-35.5-2.8-74.3 20.7-88.5 20.7-15 0-49.4-19.7-76.4-19.7C63.3 141.2 4 184.8 4 273.5q0 39.3 14.4 81.2c12.8 36.7 59 126.7 107.2 125.2 25.2-.6 43-17.9 75.8-17.9 31.8 0 48.3 17.9 76.4 17.9 48.6-.7 90.4-82.5 102.6-119.3-65.2-30.7-61.7-90-61.7-91.9zm-56.6-164.2c27.3-32.4 24.8-61.9 24-72.5-24.1 1.4-52 16.4-67.9 34.9-17.5 19.8-27.8 44.3-25.6 71.9 26.1 2 49.9-11.4 69.5-34.3z" />
    </svg>
  )
}

function PlayLogo() {
  return (
    <svg viewBox="0 0 512 512" className="size-4" aria-hidden>
      <path fill="#00D7FE" d="M47 0C34 6.8 25.3 19.2 25.3 35.3v441.3c0 16.1 8.7 28.5 21.7 35.3l256.6-256L47 0z" />
      <path fill="#00F076" d="M325.3 234.3 104.6 13l280.8 161.2-60.1 60.1z" />
      <path fill="#FFD200" d="m472.2 225.6-58.9-34.1-65.7 64.5 65.7 64.5 60.1-34.1c18-14.3 18-46.5-1.2-60.8z" />
      <path fill="#F53E5B" d="m104.6 499 280.8-161.2-60.1-60.1L104.6 499z" />
    </svg>
  )
}

function PlatformLabel({ platform }: { platform: Review["platform"] }) {
  return (
    <span className="inline-flex items-center gap-1 font-semibold text-slate-700">
      {platform === "appstore" ? (
        <>
          <AppleLogo /> App Store
        </>
      ) : (
        <>
          <PlayLogo /> Google Play
        </>
      )}
    </span>
  )
}

export default function App({
  onViewCorpus,
  onManageApps,
  refreshSignal,
}: {
  onViewCorpus: () => void
  onManageApps: () => void
  // Bumped by the parent (e.g. after returning from "Manage apps") to re-load the
  // rail from the index so registry changes (delete/add/pause) show up.
  refreshSignal: number
}) {
  const initialApp = useMemo(appCodeFromUrl, [])

  // --- Dashboard-wide index (the left rail) ---
  const [apps, setApps] = useState<AppSummary[]>([])
  const [indexLoading, setIndexLoading] = useState(true)
  const [indexError, setIndexError] = useState<string | null>(null)
  const [selected, setSelected] = useState<string>(initialApp)

  // --- Per-app review payloads, cached so re-clicking an app is instant ---
  const [payloads, setPayloads] = useState<Record<string, ReviewPayload>>({})
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  // Per-review editable reply drafts, seeded from the AI suggestion. Keyed by
  // reviewKey (appcode+platform+review_id), so one map safely spans all apps.
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [sendingKey, setSendingKey] = useState<string | null>(null)
  const [sendingAll, setSendingAll] = useState(false)
  const [dispatched, setDispatched] = useState<Set<string>>(new Set())

  // Corpus admin (feed) — seed example pairs into the RAG corpus. Dispatches the
  // workflow with action=feed. (Viewing the corpus is a separate read-only page.)
  const [feedDialogOpen, setFeedDialogOpen] = useState(false)
  const [feedMode, setFeedMode] = useState<"single" | "bulk">("single")
  const [feedReview, setFeedReview] = useState("")
  const [feedReply, setFeedReply] = useState("")
  const [feedRating, setFeedRating] = useState(5)
  const [feedBulk, setFeedBulk] = useState("")
  const [feedError, setFeedError] = useState<string | null>(null)
  const [feeding, setFeeding] = useState(false)

  const [tokenDialogOpen, setTokenDialogOpen] = useState(false)
  const [tokenDraft, setTokenDraft] = useState("")
  const [tokenError, setTokenError] = useState<string | null>(null)
  const [verifyingToken, setVerifyingToken] = useState(false)
  const [pendingKey, setPendingKey] = useState<string | null>(null)
  const [tokenNotice, setTokenNotice] = useState<string | null>(null)

  const payload = selected ? payloads[selected] ?? null : null

  // Refresh one app's rail badge from its freshly-loaded payload, so the count
  // stays accurate after replies land (and add the app to the rail if it was
  // opened directly via ?app= but isn't in the index).
  const refreshBadge = useCallback((appCode: string, data: ReviewPayload) => {
    setApps((prev) => {
      const pending = pendingOf(data)
      const name = data.app_details?.appname || appCode
      const existing = prev.find((a) => a.appcode === appCode)
      if (existing) {
        return prev.map((a) => (a.appcode === appCode ? { ...a, pending, appname: name } : a))
      }
      return [...prev, { appcode: appCode, appname: name, pending }]
    })
  }, [])

  const loadApp = useCallback(
    async (appCode: string, reconcile = false) => {
      if (!appCode) return
      console.info(`[app] loading reviews for "${appCode}"${reconcile ? " (reconcile)" : ""}`)
      // A reconcile is a silent BACKGROUND refresh that may target an app the user
      // has since navigated away from; the shared loading/error state renders
      // against the *currently selected* app, so only a foreground open owns it. A
      // background failure just leaves the optimistic overlay until the next load.
      if (!reconcile) {
        setLoading(true)
        setError(null)
      }
      try {
        const data = await fetchReviews(appCode)
        setPayloads((prev) => ({ ...prev, [appCode]: data }))
        refreshBadge(appCode, data)
        if (reconcile) {
          // The freshly-fetched list is the source of truth: any review still
          // present was NOT actually replied, so drop its optimistic "Replied"
          // overlay and show the Reply button again.
          const present = new Set(data.reviews.map((r) => reviewKey(appCode, r)))
          setDispatched((prev) => new Set([...prev].filter((key) => !present.has(key))))
        }
        setDrafts((prev) => {
          const next = { ...prev }
          for (const review of data.reviews) {
            const key = reviewKey(appCode, review)
            // Prefer reply_text when the sync set it — the APPROVED text for a
            // send-failed reply, or the closest-to-passing revision for a judge
            // hold — so the human edits/sends that, not the original first draft.
            // It's null for a normal pending review and for a safety-backstop hold,
            // which then correctly fall back to the AI suggestion.
            if (!(key in next)) next[key] = review.reply_text ?? review.suggested_reply ?? ""
          }
          return next
        })
      } catch (err) {
        console.error("[app] load failed:", err)
        if (!reconcile) setError(err instanceof Error ? err.message : String(err))
      } finally {
        if (!reconcile) setLoading(false)
      }
    },
    [refreshBadge],
  )

  // Load the dashboard index (the left rail). On the INITIAL load it picks a
  // selected app and preserves a ?app= deep-link not yet in the index. On a later
  // REFRESH (after a registry change) the index is authoritative, so the rail is
  // replaced — deleted apps drop off, and the selection moves if it's gone.
  const loadIndex = useCallback(async (initial: boolean) => {
    setIndexLoading(true)
    try {
      const idx = await fetchIndex()
      if (idx) {
        // Most-pending first (apps with new reviews on top); recency breaks ties.
        const sorted = [...idx.apps].sort(
          (a, b) => b.pending - a.pending || (b.updated_at ?? "").localeCompare(a.updated_at ?? ""),
        )
        if (initial) {
          setApps((prev) => {
            const indexed = new Set(sorted.map((a) => a.appcode))
            const extras = prev.filter((a) => !indexed.has(a.appcode))
            return [...sorted, ...extras]
          })
          setSelected((prev) => prev || sorted.find((a) => a.pending > 0)?.appcode || sorted[0]?.appcode || "")
        } else {
          setApps(sorted)
          setSelected((prev) => (sorted.some((a) => a.appcode === prev) ? prev : sorted[0]?.appcode ?? ""))
        }
      } else if (!initial) {
        setApps([]) // index absent (e.g. every app deleted) → clear the rail
        setSelected("")
      }
    } catch (err) {
      console.error("[index] load failed:", err)
      setIndexError(err instanceof Error ? err.message : String(err))
    } finally {
      setIndexLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadIndex(true)
  }, [loadIndex])

  // Re-load the rail when the parent bumps refreshSignal (returning from "Manage
  // apps"). The registry change lands on index.json ~1 min later (via the
  // workflow), so refetch now AND poll a few times to catch the rebuilt index
  // without needing a page reload.
  useEffect(() => {
    if (refreshSignal <= 0) return
    void loadIndex(false)
    const timers = [30, 60, 90].map((s) => window.setTimeout(() => void loadIndex(false), s * 1000))
    return () => timers.forEach((t) => window.clearTimeout(t))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshSignal])

  // Whenever the selected app changes: reflect it in the URL and lazy-load it.
  useEffect(() => {
    if (!selected) return
    syncUrl(selected)
    // Drop any error from the PREVIOUS app so it doesn't leak into this view. A
    // foreground loadApp also clears it, but a cache hit skips loadApp entirely —
    // without this, a failed app's error would persist after switching to a
    // successfully-cached one.
    setError(null)
    if (!payloads[selected]) void loadApp(selected)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected])

  // After a reply/batch is dispatched, re-check the store's state once the
  // workflow has had time to run (~90s). Replies that landed drop off; any that
  // failed reappear — so a partial/failed send self-corrects without a refresh.
  const reconcileTimers = useRef<number[]>([])
  const scheduleReconcile = useCallback(() => {
    const target = selected
    const id = window.setTimeout(() => {
      reconcileTimers.current = reconcileTimers.current.filter((t) => t !== id)
      void loadApp(target, true)
    }, 90_000)
    reconcileTimers.current.push(id)
  }, [loadApp, selected])

  // Cancel any pending reconcile timers on unmount so a late refetch can't fire
  // into a torn-down component (and they don't stack across many sends).
  useEffect(() => () => reconcileTimers.current.forEach((t) => window.clearTimeout(t)), [])

  async function send(review: Review) {
    const key = reviewKey(selected, review)
    const text = (drafts[key] ?? "").trim()
    if (!text) return
    if (!getToken()) {
      setPendingKey(key)
      setTokenNotice("Set up an access token once to publish replies from this dashboard.")
      return
    }
    setSendingKey(key)
    try {
      await dispatchReply({
        app_code: selected,
        platform: review.platform,
        review_id: review.review_id,
        reply_text: text,
        is_human: text !== (review.suggested_reply ?? "").trim(),
      })
      setDispatched((prev) => new Set(prev).add(key))
      toast.add({ title: "Reply sent", description: "Publishing to the store (~1 minute)." })
      scheduleReconcile()
    } catch (err) {
      if (err instanceof AuthError) {
        setPendingKey(key)
        setTokenNotice("Access token was rejected — please enter a valid token to auto-publish replies.")
      } else {
        toast.add({ title: "Reply failed", description: err instanceof Error ? err.message : String(err) })
      }
    } finally {
      setSendingKey(null)
    }
  }

  async function sendAll() {
    const items = (payload?.reviews ?? [])
      .map((review) => ({ review, text: (drafts[reviewKey(selected, review)] ?? "").trim() }))
      .filter(
        ({ review, text }) =>
          text.length > 0 && !dispatched.has(reviewKey(selected, review)) && !review.auto_replied,
      )
    if (items.length === 0) return
    if (!getToken()) {
      setTokenNotice("Set up an access token once to publish replies from this dashboard.")
      return
    }
    setSendingAll(true)
    try {
      await dispatchReplyAll(
        selected,
        items.map(({ review, text }) => ({
          platform: review.platform,
          review_id: review.review_id,
          reply_text: text,
          is_human: text !== (review.suggested_reply ?? "").trim(),
        })),
      )
      setDispatched((prev) => {
        const next = new Set(prev)
        for (const { review } of items) next.add(reviewKey(selected, review))
        return next
      })
      toast.add({
        title: `Sending ${items.length} repl${items.length === 1 ? "y" : "ies"}`,
        description: "Publishing to the store (~1 minute).",
      })
      scheduleReconcile()
    } catch (err) {
      if (err instanceof AuthError) {
        setTokenNotice("Access token was rejected — please enter a valid token to publish replies.")
      } else {
        toast.add({ title: "Send all failed", description: err instanceof Error ? err.message : String(err) })
      }
    } finally {
      setSendingAll(false)
    }
  }

  function buildFeedRecords(): FeedRecord[] | null {
    if (feedMode === "single") {
      const review = feedReview.trim()
      const reply = feedReply.trim()
      if (!review || !reply) {
        setFeedError("Both the review and the reply are required.")
        return null
      }
      return [{ review, reply, rating: feedRating }]
    }
    let parsed: unknown
    try {
      parsed = JSON.parse(feedBulk)
    } catch {
      setFeedError("Bulk input is not valid JSON.")
      return null
    }
    const list = Array.isArray(parsed) ? parsed : [parsed]
    const records: FeedRecord[] = []
    for (const item of list) {
      const review = typeof item?.review === "string" ? item.review.trim() : ""
      const reply = typeof item?.reply === "string" ? item.reply.trim() : ""
      if (!review || !reply) {
        setFeedError('Each item needs a non-empty "review" and "reply".')
        return null
      }
      const rating = Number.isFinite(item?.rating) ? Number(item.rating) : 5
      records.push({ review, reply, rating })
    }
    if (records.length === 0) {
      setFeedError("No records to feed.")
      return null
    }
    return records
  }

  async function submitFeed() {
    setFeedError(null)
    const records = buildFeedRecords()
    if (!records) return
    if (!getToken()) {
      setFeedDialogOpen(false)
      setTokenNotice("Set up an access token once to feed examples from this dashboard.")
      return
    }
    setFeeding(true)
    try {
      await dispatchFeed(selected, records)
      toast.add({
        title: `Feeding ${records.length} example${records.length === 1 ? "" : "s"}`,
        description: "Embedding into the corpus (~1 minute).",
      })
      setFeedDialogOpen(false)
      setFeedReview("")
      setFeedReply("")
      setFeedBulk("")
    } catch (err) {
      if (err instanceof AuthError) {
        setFeedDialogOpen(false)
        setTokenNotice("Access token was rejected — please enter a valid token to feed examples.")
      } else {
        setFeedError(err instanceof Error ? err.message : String(err))
      }
    } finally {
      setFeeding(false)
    }
  }


  const reviews = payload?.reviews ?? []
  // Replies dispatched this session for the SELECTED app that state hasn't
  // confirmed yet (reconcile lags ~90s). The rail badge is subtracted by this so
  // it drops the instant you reply, instead of staying stale until the refetch.
  const optimisticallyReplied = reviews.filter(
    (review) => !review.auto_replied && dispatched.has(reviewKey(selected, review)),
  ).length
  const sendableCount = reviews.filter(
    (review) =>
      (drafts[reviewKey(selected, review)] ?? "").trim().length > 0 &&
      !dispatched.has(reviewKey(selected, review)) &&
      !review.auto_replied,
  ).length

  const appName = payload?.app_details?.appname ?? selected.replaceAll("_", " ")

  return (
    <div className="flex h-svh bg-slate-50 antialiased">
      {/* ---------- Left rail: all apps (WhatsApp-web style) ---------- */}
      <aside className="flex w-72 shrink-0 flex-col border-r border-slate-200 bg-white">
        <div className="border-b border-slate-100 px-4 py-4">
          <h1 className="text-lg font-bold tracking-tight text-slate-900">Review Management</h1>
          <p className="mt-0.5 text-xs text-slate-500">All apps in one place</p>
        </div>
        <nav className="flex-1 overflow-y-auto p-2" aria-label="Apps">
          {indexLoading && apps.length === 0 && (
            <p className="p-4 text-sm text-slate-400">Loading apps…</p>
          )}
          {!indexLoading && apps.length === 0 && (
            <p className="p-4 text-sm text-slate-400">
              {indexError
                ? "Couldn't load the app list."
                : "No reviews published yet. The app list appears after the first sync runs — check back shortly."}
            </p>
          )}
          <ul className="space-y-1">
            {apps.map((app) => {
              const isActive = app.appcode === selected
              // Only the selected app has loaded reviews, so only its badge can be
              // optimistically decremented; other apps keep their index count.
              const badge = isActive
                ? Math.max(app.pending - optimisticallyReplied, 0)
                : app.pending
              return (
                <li key={app.appcode}>
                  <button
                    type="button"
                    onClick={() => setSelected(app.appcode)}
                    aria-current={isActive ? "true" : undefined}
                    className={`flex w-full items-center gap-3 rounded-lg px-3 py-2.5 text-left transition-colors ${
                      isActive ? "bg-indigo-50 ring-1 ring-indigo-200" : "hover:bg-slate-50"
                    }`}
                  >
                    <span
                      className={`flex size-9 shrink-0 items-center justify-center rounded-full text-sm font-bold uppercase ${
                        isActive ? "bg-indigo-600 text-white" : "bg-slate-200 text-slate-600"
                      }`}
                    >
                      {app.appname.slice(0, 1)}
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm font-semibold text-slate-900">{app.appname}</span>
                      <span className="block truncate font-mono text-[10px] text-slate-400">{app.appcode}</span>
                    </span>
                    {badge > 0 && (
                      <span className="inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-red-500 px-1.5 text-xs font-bold text-white">
                        {badge}
                      </span>
                    )}
                  </button>
                </li>
              )
            })}
          </ul>
        </nav>
        {/* Add / manage the connected apps (opens the registry manager). */}
        <div className="border-t border-slate-100 p-3">
          <button
            type="button"
            onClick={onManageApps}
            className="flex w-full items-center justify-center gap-2 rounded-lg border border-dashed border-slate-300 px-3 py-2.5 text-sm font-semibold text-slate-600 transition-colors hover:border-indigo-300 hover:bg-indigo-50 hover:text-indigo-600"
          >
            <Plus className="size-4" /> Add app
          </button>
        </div>
      </aside>

      {/* ---------- Right pane: selected app's reviews ---------- */}
      <main className="flex-1 overflow-y-auto">
        {!selected ? (
          <div className="mx-auto flex min-h-full max-w-xl flex-col items-center justify-center gap-3 p-8 text-center">
            <h2 className="text-xl font-bold text-slate-900">Pick an app</h2>
            <p className="text-sm text-slate-500">
              Choose an app on the left to see its Play Store and App Store reviews.
            </p>
          </div>
        ) : (
          <div className="mx-auto w-full max-w-5xl px-4 py-6 md:px-8 space-y-6">
            {/* Header */}
            <header className="flex flex-wrap items-center justify-between gap-4">
              <div>
                <h2 className="text-2xl font-bold tracking-tight text-slate-900">{appName}</h2>
                <p className="mt-1 text-sm text-slate-500">
                  Manage and respond to your Play Store and App Store reviews.
                </p>
              </div>
              <span className="text-xs font-medium text-slate-400">
                Last updated: {relativeTime(payload?.generated_at ?? null)}
              </span>
            </header>

            {/* App card */}
            <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <p className="text-xs font-medium text-slate-500">App</p>
                  <div className="mt-1 flex flex-wrap items-center gap-3">
                    <h3 className="text-xl font-bold tracking-tight text-slate-900">{appName}</h3>
                    <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-xs font-semibold text-slate-600">
                      {payload?.app_details?.appcode ?? selected}
                    </span>
                    <Badge className="bg-emerald-100 text-emerald-700 hover:bg-emerald-100">Active</Badge>
                  </div>
                </div>
                {/* Corpus (RAG training data) controls */}
                <div className="flex items-center gap-2">
                  <Button
                    variant="outline"
                    size="sm"
                    className="inline-flex items-center gap-1.5 border-slate-200 text-xs font-semibold text-slate-700 hover:bg-slate-50"
                    onClick={() => {
                      setFeedError(null)
                      setFeedDialogOpen(true)
                    }}
                    title="Add review→reply examples to the RAG corpus"
                  >
                    <Database className="size-3.5" /> Feed examples
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    className="inline-flex items-center gap-1.5 border-slate-200 text-xs font-semibold text-slate-700 hover:bg-slate-50"
                    onClick={onViewCorpus}
                    title="View the RAG corpus (all stored review→reply examples)"
                  >
                    <Eye className="size-3.5" /> View corpus
                  </Button>
                </div>
              </div>
            </section>

            {/* Reviews */}
            <section>
              <div className="mb-4 flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <h3 className="text-base font-semibold text-slate-900">New Reviews</h3>
                  {reviews.length > 0 && (
                    <span className="inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-red-500 px-1.5 text-xs font-bold text-white">
                      {reviews.length}
                    </span>
                  )}
                </div>
                {sendableCount > 0 && (
                  <Button
                    size="sm"
                    className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-4 text-xs font-semibold text-white shadow-sm hover:bg-indigo-700 transition-all"
                    onClick={() => void sendAll()}
                    disabled={sendingAll}
                  >
                    {sendingAll ? "Sending…" : `Send All (${sendableCount})`}
                    <Send className="size-3" />
                  </Button>
                )}
              </div>

              {error && (
                <p className="rounded-md border border-destructive/50 bg-destructive/10 p-4 text-sm">{error}</p>
              )}
              {loading && !payload && <p className="p-6 text-center text-muted-foreground">Loading…</p>}
              {payload && reviews.length === 0 && (
                <p className="rounded-md border border-dashed p-8 text-center text-muted-foreground">
                  🎉 No reviews awaiting a reply.
                </p>
              )}

              <div className="space-y-4">
                {reviews.map((review) => {
                  const key = reviewKey(selected, review)
                  const draft = drafts[key] ?? ""
                  const isCustom =
                    draft.trim() !== (review.suggested_reply ?? "").trim() || !review.suggested_reply
                  const isDispatched = dispatched.has(key)
                  const isAutoReplied = review.auto_replied === true
                  const limit = REPLY_LIMIT[review.platform]
                  const displayValue = isAutoReplied ? review.reply_text ?? "" : draft
                  const atLimit = draft.length >= limit
                  const canRestore =
                    !!review.suggested_reply && isCustom && !isDispatched && !isAutoReplied
                  return (
                    <article
                      key={key}
                      className="group rounded-2xl border border-slate-200 bg-white p-5 shadow-sm transition-all hover:border-slate-300 hover:shadow-md"
                    >
                      <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
                        {/* Review content */}
                        <div className="lg:col-span-6 space-y-3">
                          <div className="flex items-start justify-between gap-4">
                            <div className="space-y-1">
                              <p className="text-sm font-bold text-slate-900 tracking-tight">{review.reviewer}</p>
                              <div className="flex items-center gap-2 text-xs text-slate-500 font-medium">
                                <PlatformLabel platform={review.platform} />
                                <span>•</span>
                                <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-slate-600">
                                  {review.territory_or_language}
                                </span>
                              </div>
                            </div>
                            <Stars rating={review.rating} />
                          </div>

                          <div className="space-y-1.5 pt-1">
                            {review.title && <h4 className="text-sm font-bold text-slate-900">{review.title}</h4>}
                            <p className="whitespace-pre-wrap text-xs leading-relaxed text-slate-600">
                              {review.body}
                            </p>
                          </div>
                          <div className="flex items-center gap-2 text-xs text-slate-400 pt-1">
                            <span className="inline-flex items-center gap-1">🗓 Posted: {formatDate(review.reviewed_at)}</span>
                          </div>
                        </div>

                        {/* AI reply panel */}
                        <div className="lg:col-span-6 flex flex-col rounded-xl border border-violet-100 bg-gradient-to-b from-violet-50/40 to-slate-50/60 p-4 space-y-3">
                          <div className="flex items-center justify-between">
                            <p className="flex items-center gap-1.5 text-xs font-semibold text-violet-700">
                              {isCustom ? (
                                <>
                                  <PencilLine className="size-3.5" /> Custom Reply
                                </>
                              ) : (
                                <>
                                  <Sparkles className="size-3.5" /> AI Suggested Reply
                                </>
                              )}
                            </p>
                            {canRestore && (
                              <button
                                type="button"
                                onClick={() => setDrafts((prev) => ({ ...prev, [key]: review.suggested_reply ?? "" }))}
                                className="flex items-center gap-1 text-[11px] font-medium text-slate-500 hover:text-violet-600 transition-colors"
                                title="Restore the original AI suggestion"
                              >
                                <RotateCcw className="size-3" /> Restore
                              </button>
                            )}
                          </div>

                          {review.vet_outcome === "held" && (
                            <p className="rounded-md bg-amber-50 px-2.5 py-1.5 text-[11px] leading-snug text-amber-800">
                              <span className="font-semibold">Auto-reply held.</span>{" "}
                              {review.vet_reason ?? "the automated reviewer did not approve the reply"}
                              {typeof review.vet_attempts === "number"
                                ? ` (after ${review.vet_attempts} attempt${review.vet_attempts === 1 ? "" : "s"})`
                                : ""}
                              . Please review and send.
                            </p>
                          )}
                          {review.vet_outcome === "send_failed" && (
                            <p className="rounded-md bg-amber-50 px-2.5 py-1.5 text-[11px] leading-snug text-amber-800">
                              <span className="font-semibold">Approved but not sent.</span>{" "}
                              {review.vet_reason ?? "please send it manually"}.
                            </p>
                          )}
                          {!review.vet_outcome && !isAutoReplied && review.suggest_reason && (
                            <p
                              title={review.suggest_reason}
                              className="line-clamp-2 cursor-help rounded-md bg-slate-100 px-2.5 py-1.5 text-[11px] leading-snug text-slate-600"
                            >
                              <span className="font-semibold text-slate-700">No reply drafted.</span>{" "}
                              {review.suggest_reason}
                            </p>
                          )}

                          <Textarea
                            value={displayValue}
                            maxLength={limit}
                            onChange={(event) =>
                              setDrafts((prev) => ({ ...prev, [key]: event.target.value.slice(0, limit) }))
                            }
                            disabled={isDispatched || isAutoReplied}
                            rows={4}
                            placeholder="Write a reply…"
                            className={`min-h-[100px] flex-1 resize-y rounded-lg bg-white text-xs leading-relaxed text-slate-800 shadow-sm focus:ring-1 ${
                              atLimit
                                ? "border-red-500 focus:border-red-500 focus:ring-red-500"
                                : "border-slate-200 focus:border-violet-500 focus:ring-violet-500"
                            }`}
                          />

                          <div className="flex items-center justify-between gap-2 pt-1">
                            <span
                              key={atLimit ? "at" : "under"}
                              className={`text-[11px] font-semibold tabular-nums ${
                                atLimit ? "animate-limit-shake text-red-500" : "text-slate-400"
                              }`}
                            >
                              {displayValue.length}/{limit} chars
                            </span>
                            {isAutoReplied ? (
                              <div className="flex items-center gap-2">
                                {typeof review.vet_attempts === "number" && review.vet_attempts > 0 && (
                                  <span className="text-[11px] text-slate-400">
                                    {review.vet_attempts === 1
                                      ? "passed review first try"
                                      : `passed review on attempt ${review.vet_attempts}`}
                                  </span>
                                )}
                                <Badge className="bg-sky-100 text-sky-700 hover:bg-sky-100">
                                  <Sparkles className="mr-1 size-3" /> Auto replied
                                </Badge>
                              </div>
                            ) : isDispatched ? (
                              <Badge className="bg-emerald-100 text-emerald-700 hover:bg-emerald-100">
                                <Check className="mr-1 size-3" /> Replied
                              </Badge>
                            ) : (
                              <Button
                                size="sm"
                                className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-4 text-xs font-semibold text-white shadow-sm hover:bg-indigo-700 transition-all"
                                onClick={() => void send(review)}
                                disabled={sendingKey === key || !draft.trim()}
                              >
                                {sendingKey === key ? "Sending…" : "Reply"}
                                <Send className="size-3" />
                              </Button>
                            )}
                          </div>
                        </div>
                      </div>
                    </article>
                  )
                })}
              </div>
            </section>
          </div>
        )}
      </main>

      {/* Access-token notification (action card, bottom-right) */}
      {tokenNotice && (
        <div className="fixed right-4 bottom-4 z-50 w-[360px] max-w-[calc(100vw-2rem)] rounded-xl border border-slate-200 bg-white p-4 shadow-xl">
          <button
            type="button"
            onClick={() => setTokenNotice(null)}
            className="absolute right-3 top-3 text-slate-400 hover:text-slate-600"
            aria-label="Dismiss"
          >
            <X className="size-4" />
          </button>
          <div className="flex gap-3">
            <span className="mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full bg-red-500 text-xs font-bold text-white">
              !
            </span>
            <div className="pr-4">
              <p className="text-sm font-semibold text-slate-900">Access token needed</p>
              <p className="mt-1 text-sm text-slate-600">{tokenNotice}</p>
              <div className="mt-3 flex items-center gap-4">
                <Button
                  size="sm"
                  className="bg-slate-900 text-white hover:bg-slate-800"
                  onClick={() => {
                    setTokenNotice(null)
                    setTokenDialogOpen(true)
                  }}
                >
                  Enter Token
                </Button>
                <button
                  type="button"
                  onClick={() => setTokenNotice(null)}
                  className="text-sm font-medium text-slate-500 hover:text-slate-700"
                >
                  Dismiss
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Feed examples dialog */}
      <Dialog open={feedDialogOpen} onOpenChange={setFeedDialogOpen}>
        <DialogContent className="flex max-h-[85vh] flex-col sm:max-w-lg border-slate-200 bg-white text-slate-900 shadow-xl">
          <DialogHeader>
            <DialogTitle>Feed examples into the corpus</DialogTitle>
            <DialogDescription>
              Add past review→reply pairs for the AI to learn our voice from. Each is tagged with this app (
              {payload?.app_details?.appcode ?? selected}) and its type automatically.
            </DialogDescription>
          </DialogHeader>

          {/* Scrollable body: a large bulk JSON paste scrolls here instead of
              pushing the footer (Feed button) off-screen. */}
          <div className="min-h-0 flex-1 space-y-4 overflow-y-auto pr-1">
          <div className="flex gap-2">
            <Button variant={feedMode === "single" ? "default" : "outline"} size="sm" onClick={() => setFeedMode("single")}>
              Single
            </Button>
            <Button variant={feedMode === "bulk" ? "default" : "outline"} size="sm" onClick={() => setFeedMode("bulk")}>
              Bulk JSON
            </Button>
          </div>

          {feedMode === "single" ? (
            <div className="space-y-3">
              <div className="space-y-1">
                <label className="text-xs font-semibold text-slate-600">Review</label>
                <Textarea
                  value={feedReview}
                  onChange={(event) => setFeedReview(event.target.value)}
                  rows={3}
                  placeholder="The reviewer's words…"
                  className="bg-white text-sm"
                />
              </div>
              <div className="space-y-1">
                <label className="text-xs font-semibold text-slate-600">Reply</label>
                <Textarea
                  value={feedReply}
                  onChange={(event) => setFeedReply(event.target.value)}
                  rows={3}
                  placeholder="The human reply to learn from…"
                  className="bg-white text-sm"
                />
              </div>
              <div className="flex items-center gap-2">
                <label className="text-xs font-semibold text-slate-600">Rating</label>
                {[1, 2, 3, 4, 5].map((n) => (
                  <button
                    key={n}
                    type="button"
                    onClick={() => setFeedRating(n)}
                    className={`size-7 rounded text-xs font-semibold transition-colors ${
                      feedRating === n ? "bg-amber-400 text-white" : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                    }`}
                  >
                    {n}
                  </button>
                ))}
              </div>
            </div>
          ) : (
            <div className="space-y-1">
              <label className="text-xs font-semibold text-slate-600">JSON array of {"{ review, reply, rating }"}</label>
              <Textarea
                value={feedBulk}
                onChange={(event) => setFeedBulk(event.target.value)}
                rows={8}
                placeholder={'[\n  {"review": "...", "reply": "...", "rating": 5}\n]'}
                className="max-h-[45vh] bg-white font-mono text-xs"
              />
            </div>
          )}

          {feedError && <p className="text-xs font-medium text-red-500">{feedError}</p>}
          </div>

          <DialogFooter>
            <Button variant="outline" onClick={() => setFeedDialogOpen(false)}>
              Cancel
            </Button>
            <Button className="bg-indigo-600 text-white hover:bg-indigo-700" disabled={feeding} onClick={() => void submitFeed()}>
              {feeding ? "Feeding…" : "Feed"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* First-use token dialog */}
      <Dialog open={tokenDialogOpen} onOpenChange={setTokenDialogOpen}>
        <DialogContent className="sm:max-w-lg border-slate-200 bg-white text-slate-900 shadow-xl">
          <DialogHeader>
            <DialogTitle>GitHub access token needed</DialogTitle>
            <DialogDescription>
              Create a fine-grained personal access token with access to ONLY the {REPO_NAME} repository and the single
              permission "Actions: Read and write", then paste it here. It is stored only in this browser.
            </DialogDescription>
          </DialogHeader>
          <Input
            type="password"
            className={`bg-white ${tokenError ? "border-red-500 focus:border-red-500 focus:ring-red-500" : ""}`}
            value={tokenDraft}
            onChange={(event) => {
              setTokenDraft(event.target.value)
              if (tokenError) setTokenError(null)
            }}
            placeholder="github_pat_…"
          />
          {tokenError && <p className="text-xs font-medium text-red-500">{tokenError}</p>}
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => {
                setTokenError(null)
                setTokenDialogOpen(false)
              }}
            >
              Cancel
            </Button>
            <Button
              className="bg-indigo-600 text-white hover:bg-indigo-700"
              disabled={!tokenDraft.trim() || verifyingToken}
              onClick={() => {
                void (async () => {
                  if (!isValidToken(tokenDraft)) {
                    setTokenError(
                      'That doesn\'t look like a fine-grained token. It should start with "github_pat_" and be 93 characters long.',
                    )
                    return
                  }
                  setTokenError(null)
                  setVerifyingToken(true)
                  const check = await verifyToken(tokenDraft)
                  setVerifyingToken(false)
                  if (!check.ok) {
                    setTokenError(check.message)
                    return
                  }
                  saveToken(tokenDraft)
                  setTokenDraft("")
                  setTokenDialogOpen(false)
                  const retry = pendingKey
                  setPendingKey(null)
                  toast.add({
                    title: "Token verified & saved",
                    description: retry ? "Click Reply again to send." : "You can now send replies.",
                  })
                })()
              }}
            >
              {verifyingToken ? "Verifying…" : "Save token"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
