import { useEffect, useRef, useState } from "react"
import { ArrowLeft, Pause, Play, Trash2, PencilLine } from "lucide-react"
import { toast } from "@/components/ui/toast"
import { TokenDialog } from "@/components/TokenDialog"
import {
  AuthError,
  dispatchAppDelete,
  dispatchAppStatus,
  dispatchAppUpsert,
  dispatchBaselineSync,
  getToken,
  type AppInput,
} from "@/lib/github"
import { fetchApps, fetchIndex } from "@/lib/data"
import type { AppConfig } from "@/lib/types"

const APPCODE_RE = /^[A-Za-z0-9_]{1,64}$/
// Mirrors the server gate (app_registry.py `_SLUG_RE`) so a bad slug is caught
// in the form instead of silently failing the workflow (phantom app). This set
// is a strict superset of a real Infisical slug (lowercase/digits/-/_, ≤64), so
// it never rejects a valid one.
const SLUG_RE = /^[A-Za-z0-9_-]{1,128}$/

const EMPTY_FORM: AppInput = {
  appcode: "",
  appname: "",
  infisical_slug: "",
  type: "",
  autoreply: false,
  features: "",
}

/**
 * Add / manage the connected apps. Every change is a token-gated workflow
 * dispatch that writes apps.json on R2 (the sync's source of truth) — so edits
 * take ~1 minute to land; the UI updates optimistically and offers a refresh.
 */
export default function AppsManager({ onBack }: { onBack: () => void }) {
  const [tab, setTab] = useState<"add" | "list">("add")
  const [apps, setApps] = useState<AppConfig[]>([])
  const [loading, setLoading] = useState(true)
  // False until the R2 registry exists: before the first write we can only show
  // the rail's apps (appcode/appname/status) — enough to pause/purge, but not to
  // edit — and any save materializes the full registry from the repo seed.
  const [registryReady, setRegistryReady] = useState(true)

  const [form, setForm] = useState<AppInput>(EMPTY_FORM)
  const [editing, setEditing] = useState(false) // editing an existing app (appcode locked)
  const [formError, setFormError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const [busyCode, setBusyCode] = useState<string | null>(null)

  const [tokenOpen, setTokenOpen] = useState(false)
  const [tokenNotice, setTokenNotice] = useState<string | null>(null)
  const pending = useRef<null | (() => Promise<void>)>(null)

  async function load() {
    setLoading(true)
    try {
      const payload = await fetchApps()
      if (payload) {
        setApps(payload.apps)
        setRegistryReady(true)
      } else {
        // No registry on R2 yet — fall back to the rail so apps are still visible.
        const index = await fetchIndex()
        setApps(
          (index?.apps ?? []).map((a) => ({
            appcode: a.appcode,
            appname: a.appname,
            infisical_slug: "",
            type: "",
            autoreply: false,
            features: "",
            status: a.status ?? "active",
          })),
        )
        setRegistryReady(false)
      }
    } catch (err) {
      toast.add({ title: "Could not load apps", description: err instanceof Error ? err.message : String(err) })
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
  }, [])

  function resetForm() {
    setForm(EMPTY_FORM)
    setEditing(false)
    setFormError(null)
  }

  function startEdit(app: AppConfig) {
    setForm({
      appcode: app.appcode,
      appname: app.appname,
      infisical_slug: app.infisical_slug,
      type: app.type,
      autoreply: app.autoreply,
      features: app.features,
    })
    setEditing(true)
    setFormError(null)
    setTab("add")
  }

  // Run a dispatch, prompting for a token first if none is saved (then retrying).
  async function withAuth(action: () => Promise<void>, notice: string) {
    if (!getToken()) {
      pending.current = action
      setTokenNotice(notice)
      setTokenOpen(true)
      return
    }
    try {
      await action()
    } catch (err) {
      if (err instanceof AuthError) {
        pending.current = action
        setTokenNotice("Access token was rejected — paste a valid token to continue.")
        setTokenOpen(true)
        return
      }
      toast.add({ title: "Action failed", description: err instanceof Error ? err.message : String(err) })
    }
  }

  async function submitForm() {
    setFormError(null)
    const appcode = form.appcode.trim()
    if (!APPCODE_RE.test(appcode)) {
      setFormError("appcode must be 1–64 letters, digits or underscore (it names the app's files).")
      return
    }
    if (!form.appname.trim()) {
      setFormError("App name is required.")
      return
    }
    const slug = form.infisical_slug.trim()
    if (!SLUG_RE.test(slug)) {
      setFormError("Infisical slug is required (letters, digits, '-' or '_') — the project holding this app's store keys.")
      return
    }
    const payload: AppInput = {
      appcode,
      appname: form.appname.trim(),
      infisical_slug: slug,
      // Free-form, but normalize to trimmed lowercase to match the server + the
      // corpus rows (retrieval filters on the exact stored value).
      type: form.type.trim().toLowerCase(),
      autoreply: form.autoreply,
      features: form.features.trim(),
    }
    setSubmitting(true)
    await withAuth(async () => {
      await dispatchAppUpsert(payload)
      if (!editing) {
        // Baseline the new app now: dispatch its first review sync (set-matrix
        // polls apps.json, so this can fire before the registry write lands).
        // Best-effort — it also baselines on the next cron if this doesn't run.
        try {
          await dispatchBaselineSync(payload.appcode)
        } catch (err) {
          console.warn("[apps] baseline sync dispatch failed (app still baselines on next cron)", err)
        }
      }
      toast.add({
        title: editing ? `Saving ${payload.appcode}` : `Adding ${payload.appcode}`,
        description: editing
          ? "Updating the registry on R2 (~1 minute)."
          : "Adding to the registry and baselining it now (~1 minute). New reviews then show from the next scheduled sync.",
      })
      // Optimistic: reflect the change locally so the list is immediately useful.
      // On an EDIT keep the existing status — the server preserves it (the edit
      // form never sends status), so forcing "active" would wrongly un-pause a
      // paused app in the UI. Only a brand-new app defaults to active.
      setApps((prev) => {
        const exists = prev.some((a) => a.appcode === payload.appcode)
        if (exists) {
          return prev.map((a) => (a.appcode === payload.appcode ? { ...a, ...payload } : a))
        }
        return [...prev, { ...payload, status: "active" }]
      })
      setRegistryReady(true)
      resetForm()
      setTab("list")
    }, "Set up an access token once to manage apps from this dashboard.")
    setSubmitting(false)
  }

  async function toggleStatus(app: AppConfig) {
    const next = app.status === "paused" ? "active" : "paused"
    setBusyCode(app.appcode)
    await withAuth(async () => {
      await dispatchAppStatus(app.appcode, next)
      toast.add({ title: next === "paused" ? `Pausing ${app.appcode}` : `Activating ${app.appcode}`, description: "Updating the registry (~1 minute)." })
      setApps((prev) => prev.map((a) => (a.appcode === app.appcode ? { ...a, status: next } : a)))
    }, "Set up an access token once to manage apps from this dashboard.")
    setBusyCode(null)
  }

  async function remove(app: AppConfig) {
    if (!window.confirm(`Delete "${app.appname}" (${app.appcode})?\n\nThis removes the app from the registry and deletes its reviews and state on R2. The corpus examples it contributed are kept. This cannot be undone.`)) {
      return
    }
    setBusyCode(app.appcode)
    await withAuth(async () => {
      await dispatchAppDelete(app.appcode)
      toast.add({ title: `Deleting ${app.appcode}`, description: "Removing the app and its data (~1 minute)." })
      setApps((prev) => prev.filter((a) => a.appcode !== app.appcode))
    }, "Set up an access token once to manage apps from this dashboard.")
    setBusyCode(null)
  }

  return (
    <div className="min-h-svh bg-slate-50 antialiased">
      <TokenDialog
        open={tokenOpen}
        onOpenChange={setTokenOpen}
        notice={tokenNotice}
        onSuccess={() => {
          const action = pending.current
          pending.current = null
          // Re-run through withAuth so the retried dispatch keeps the same
          // try/catch (a non-auth failure is toasted, not silently swallowed).
          if (action) void withAuth(action, tokenNotice ?? "")
        }}
      />

      <header className="sticky top-0 z-10 border-b border-slate-200 bg-white/90 backdrop-blur">
        <div className="mx-auto flex max-w-4xl items-center gap-3 px-4 py-3">
          <button
            type="button"
            onClick={onBack}
            className="flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-sm font-medium text-slate-600 hover:bg-slate-100"
          >
            <ArrowLeft className="size-4" /> Back
          </button>
          <h1 className="text-lg font-bold tracking-tight text-slate-900">Manage apps</h1>
          <div className="ml-auto flex rounded-lg bg-slate-100 p-0.5 text-sm font-medium">
            <button
              type="button"
              onClick={() => { resetForm(); setTab("add") }}
              className={`rounded-md px-3 py-1.5 ${tab === "add" ? "bg-white text-indigo-600 shadow-sm" : "text-slate-500"}`}
            >
              {editing ? "Edit app" : "Add app"}
            </button>
            <button
              type="button"
              onClick={() => setTab("list")}
              className={`rounded-md px-3 py-1.5 ${tab === "list" ? "bg-white text-indigo-600 shadow-sm" : "text-slate-500"}`}
            >
              All apps
            </button>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-4xl px-4 py-6">
        {tab === "add" ? (
          <form
            className="space-y-4 rounded-xl border border-slate-200 bg-white p-5 shadow-sm"
            onSubmit={(e) => { e.preventDefault(); void submitForm() }}
          >
            <div className="grid gap-4 sm:grid-cols-2">
              <label className="block">
                <span className="mb-1 block text-sm font-semibold text-slate-700">App code</span>
                <input
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm text-slate-900 disabled:bg-slate-100 disabled:text-slate-500"
                  value={form.appcode}
                  disabled={editing}
                  placeholder="e.g. D1AS_D1IS"
                  onChange={(e) => setForm((f) => ({ ...f, appcode: e.target.value }))}
                />
                <span className="mt-1 block text-xs text-slate-400">{editing ? "Immutable — names the app's files." : "Letters, digits, underscore. Names the app's R2 files + URL; can't change later."}</span>
              </label>
              <label className="block">
                <span className="mb-1 block text-sm font-semibold text-slate-700">App name</span>
                <input
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900"
                  value={form.appname}
                  placeholder="e.g. Airlines70"
                  onChange={(e) => setForm((f) => ({ ...f, appname: e.target.value }))}
                />
                <span className="mt-1 block text-xs text-slate-400">Display name shown on the dashboard.</span>
              </label>
              <label className="block">
                <span className="mb-1 block text-sm font-semibold text-slate-700">Infisical slug</span>
                <input
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm text-slate-900"
                  value={form.infisical_slug}
                  placeholder="e.g. airlines70"
                  onChange={(e) => setForm((f) => ({ ...f, infisical_slug: e.target.value }))}
                />
                <span className="mt-1 block text-xs text-slate-400">The Infisical project holding this app's store API keys (set up separately).</span>
              </label>
              <label className="block">
                <span className="mb-1 block text-sm font-semibold text-slate-700">Type</span>
                <input
                  className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900"
                  value={form.type}
                  placeholder="e.g. flight, car, hotel, insurance"
                  onChange={(e) => setForm((f) => ({ ...f, type: e.target.value }))}
                />
                <span className="mt-1 block text-xs text-slate-400">Any category (stored lowercase). RAG retrieval only pulls examples from the same type.</span>
              </label>
            </div>

            <label className="block">
              <span className="mb-1 block text-sm font-semibold text-slate-700">Summary <span className="font-normal text-slate-400">(optional)</span></span>
              <textarea
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900"
                rows={3}
                value={form.features}
                placeholder="A short summary of the app and its main features."
                onChange={(e) => setForm((f) => ({ ...f, features: e.target.value }))}
              />
              <span className="mt-1 block text-xs text-slate-400">A brief description of what the app does and its features.</span>
            </label>

            <label className="flex items-center gap-2.5">
              <input
                type="checkbox"
                className="size-4 rounded border-slate-300 text-indigo-600"
                checked={form.autoreply}
                onChange={(e) => setForm((f) => ({ ...f, autoreply: e.target.checked }))}
              />
              <span className="text-sm font-medium text-slate-700">Auto-reply</span>
              <span className="text-xs text-slate-400">Auto-send replies that clear the RAG gate (otherwise draft-only).</span>
            </label>

            {formError && <p className="text-sm font-medium text-red-600">{formError}</p>}

            <div className="flex items-center gap-2 pt-1">
              <button
                type="submit"
                disabled={submitting}
                className="rounded-lg bg-indigo-600 px-4 py-2 text-sm font-semibold text-white hover:bg-indigo-700 disabled:opacity-60"
              >
                {submitting ? "Saving…" : editing ? "Save changes" : "Add app"}
              </button>
              {editing && (
                <button type="button" onClick={resetForm} className="rounded-lg px-3 py-2 text-sm font-medium text-slate-500 hover:bg-slate-100">
                  Cancel edit
                </button>
              )}
            </div>
          </form>
        ) : (
          <div className="space-y-3">
            <div className="flex items-center justify-between">
              <p className="text-sm text-slate-500">{apps.length} app{apps.length === 1 ? "" : "s"}</p>
              <button type="button" onClick={() => void load()} className="text-sm font-medium text-indigo-600 hover:underline">Refresh</button>
            </div>
            {!registryReady && (
              <p className="rounded-lg bg-amber-50 px-3 py-2 text-xs text-amber-700">
                Showing the rail's apps. Full details (slug, type, features) and editing become available after the first save materializes the registry on R2.
              </p>
            )}
            {loading && <p className="text-sm text-slate-400">Loading…</p>}
            {!loading && apps.length === 0 && <p className="text-sm text-slate-400">No apps yet — add one.</p>}
            <ul className="space-y-2">
              {apps.map((app) => (
                <li key={app.appcode} className="flex flex-wrap items-center gap-3 rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <span className="font-semibold text-slate-900">{app.appname}</span>
                      <span className="font-mono text-xs text-slate-400">{app.appcode}</span>
                      <span className={`rounded-full px-2 py-0.5 text-xs font-medium ${app.status === "paused" ? "bg-slate-100 text-slate-500" : "bg-emerald-100 text-emerald-700"}`}>
                        {app.status === "paused" ? "Paused" : "Active"}
                      </span>
                      {app.autoreply && <span className="rounded-full bg-indigo-100 px-2 py-0.5 text-xs font-medium text-indigo-700">Auto-reply</span>}
                    </div>
                    <div className="mt-1 text-xs text-slate-500">
                      {app.type && <span className="mr-3">type: {app.type}</span>}
                      {app.infisical_slug && <span className="mr-3 font-mono">{app.infisical_slug}</span>}
                      {app.features && <span>· {app.features}</span>}
                    </div>
                  </div>
                  <div className="flex items-center gap-1">
                    <button
                      type="button"
                      onClick={() => startEdit(app)}
                      disabled={!registryReady || busyCode === app.appcode}
                      title={registryReady ? "Edit" : "Available after the registry is created"}
                      className="flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-sm font-medium text-slate-600 hover:bg-slate-100 disabled:opacity-40"
                    >
                      <PencilLine className="size-4" />
                    </button>
                    <button
                      type="button"
                      onClick={() => void toggleStatus(app)}
                      disabled={busyCode === app.appcode}
                      className="flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-sm font-medium text-slate-600 hover:bg-slate-100 disabled:opacity-40"
                    >
                      {app.status === "paused" ? <Play className="size-4" /> : <Pause className="size-4" />}
                      {app.status === "paused" ? "Activate" : "Pause"}
                    </button>
                    <button
                      type="button"
                      onClick={() => void remove(app)}
                      disabled={busyCode === app.appcode}
                      className="flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-sm font-medium text-red-600 hover:bg-red-50 disabled:opacity-40"
                    >
                      <Trash2 className="size-4" /> Delete
                    </button>
                  </div>
                </li>
              ))}
            </ul>
          </div>
        )}
      </main>
    </div>
  )
}
