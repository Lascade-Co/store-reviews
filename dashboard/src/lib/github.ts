import type { Platform } from "./types"

// The reply workflow lives in the central review-sync repo.
const OWNER = import.meta.env.VITE_GITHUB_OWNER || "Lascade-Co"
const REPO = import.meta.env.VITE_GITHUB_REPO || "store-reviews"
const WORKFLOW = import.meta.env.VITE_REPLY_WORKFLOW || "reply-review.yml"
// The app-registry workflow (add / edit / pause / delete apps on R2).
const REGISTRY_WORKFLOW = import.meta.env.VITE_REGISTRY_WORKFLOW || "app-registry.yml"
// The review-sync workflow (dispatched for a just-added app to baseline it now).
const SYNC_WORKFLOW = import.meta.env.VITE_SYNC_WORKFLOW || "review-sync.yml"
const REF = import.meta.env.VITE_REPLY_REF || "main"

const TOKEN_KEY = "gh_dispatch_token"

// Fine-grained PAT format (verified against GitHub's token structure):
// `github_pat_` + 22 alphanumerics + `_` + 59 alphanumerics = 93 chars total.
// This is a shape check (the real second segment carries a checksum), so it
// catches obvious typos/garbage before a wasted API round-trip; GitHub is the
// final authority on validity.
const FINE_GRAINED_PAT = /^github_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}$/

export function isValidToken(token: string): boolean {
  return FINE_GRAINED_PAT.test(token.trim())
}

export type TokenCheck =
  | { ok: true }
  | { ok: false; reason: "invalid" | "no-access" | "network" | "other"; message: string }

/**
 * Verify a token online with a side-effect-free read: GET /repos/{owner}/{repo}.
 * The token's mandatory "Metadata: read" permission is enough to read the repo
 * object, so this confirms the token is real, not expired, AND can see the repo
 * the reply workflow lives in — without triggering anything.
 *   200 → valid + has repo access
 *   401 → token invalid or expired
 *   404 → token valid but cannot see this repo (fine-grained tokens 404, not 403)
 */
export async function verifyToken(token: string): Promise<TokenCheck> {
  let res: Response
  try {
    res = await fetch(`https://api.github.com/repos/${OWNER}/${REPO}`, {
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token.trim()}`,
        "X-GitHub-Api-Version": "2022-11-28",
      },
    })
  } catch {
    return { ok: false, reason: "network", message: "Could not reach GitHub to verify the token — check your connection." }
  }
  if (res.status === 200) return { ok: true }
  if (res.status === 401) {
    return { ok: false, reason: "invalid", message: "Token is invalid or expired — create a new one and paste it here." }
  }
  if (res.status === 404) {
    return {
      ok: false,
      reason: "no-access",
      message: `Token is valid but cannot access ${OWNER}/${REPO}. Give it access to this repository (and org approval if required).`,
    }
  }
  if (res.status === 403) {
    return {
      ok: false,
      reason: "other",
      message: "GitHub returned 403 (forbidden or rate-limited) — wait a moment and try again.",
    }
  }
  return { ok: false, reason: "other", message: `GitHub returned HTTP ${res.status} while verifying the token.` }
}

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY)
}

export function saveToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token.trim())
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY)
}

export class AuthError extends Error {}

export interface ReplyItem {
  platform: Platform
  review_id: string
  reply_text: string
  // True when the operator wrote or edited this reply (vs. accepting an AI
  // suggestion unchanged). Only human replies seed the RAG corpus.
  is_human: boolean
}

/**
 * Fire the reply workflow with the given inputs and handle the HTTP result.
 * GitHub returns 204 on success — the workflow then sends the reply(ies) to the
 * store and rebuilds the app's data file.
 */
async function dispatchWorkflow(
  inputs: Record<string, string>,
  label: string,
  workflow: string = WORKFLOW,
): Promise<void> {
  const token = getToken()
  if (!token) throw new AuthError("No access token saved")

  console.info(`[dispatch] dispatching ${workflow}@${REF} on ${OWNER}/${REPO} (${label})`)
  const res = await fetch(
    `https://api.github.com/repos/${OWNER}/${REPO}/actions/workflows/${workflow}/dispatches`,
    {
      method: "POST",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "X-GitHub-Api-Version": "2022-11-28",
      },
      body: JSON.stringify({ ref: REF, inputs }),
    },
  )

  if (res.status === 204) {
    console.info("[dispatch] dispatch accepted (204) — watch the run at " +
      `https://github.com/${OWNER}/${REPO}/actions/workflows/${workflow}`)
    return
  }
  const detail = await res.text().catch(() => "")
  console.error(`[dispatch] dispatch FAILED: HTTP ${res.status}`, detail.slice(0, 300))
  if (res.status === 401 || res.status === 403) {
    console.error("[dispatch] token rejected — it may be expired, mistyped, or missing the 'Actions: Read and write' permission on this repository. It has been cleared; enter a fresh one.")
    clearToken()
    throw new AuthError("Access token was rejected — please enter a valid token")
  }
  if (res.status === 404) {
    console.error(`[dispatch] 404 — GitHub can't see ${workflow} on branch '${REF}' of ${OWNER}/${REPO}. Causes: the workflow not merged to the default branch yet, OR the token's repository access doesn't include this repo (fine-grained tokens get 404, not 403, for repos they can't see).`)
  }
  if (res.status === 422) {
    console.error("[dispatch] 422 — the workflow rejected the inputs (name mismatch or missing input). Compare the dispatched inputs with reply-review.yml's inputs.")
  }
  throw new Error(`Dispatch failed (HTTP ${res.status}) ${detail.slice(0, 200)}`)
}

/** Send one reply (single mode). */
export function dispatchReply(input: {
  app_code: string
  platform: Platform
  review_id: string
  reply_text: string
  is_human: boolean
}): Promise<void> {
  return dispatchWorkflow(
    {
      action: "reply",
      app_code: input.app_code,
      platform: input.platform,
      review_id: input.review_id,
      reply_text: input.reply_text,
      is_human: String(input.is_human),
    },
    `single ${input.platform}/${input.review_id}`,
  )
}

/**
 * Send every reply in one workflow run (batch mode). The workflow detects batch
 * mode from a non-empty `replies` array, so no `reply_all` flag is needed here.
 */
export function dispatchReplyAll(app_code: string, replies: ReplyItem[]): Promise<void> {
  return dispatchWorkflow(
    { action: "reply", app_code, replies: JSON.stringify(replies) },
    `batch ${replies.length} repl${replies.length === 1 ? "y" : "ies"}`,
  )
}

// One review->reply example to seed into the RAG corpus. app/type are stamped
// server-side from the current app (the dashboard is scoped to one app), so the
// UI only supplies the text and rating.
export interface FeedRecord {
  review: string
  reply: string
  rating: number
}

/**
 * Feed example pairs into the RAG corpus (action=feed). The workflow embeds each
 * review and upserts it into the LanceDB table immediately.
 */
export function dispatchFeed(app_code: string, records: FeedRecord[]): Promise<void> {
  return dispatchWorkflow(
    { action: "feed", app_code, payload: JSON.stringify(records) },
    `feed ${records.length} pair${records.length === 1 ? "" : "s"}`,
  )
}

// One corpus row being edited in place — identity fields (key/app/type/store/
// lang) are preserved; the review text, reply, and rating are what change. The
// server upserts BY KEY, so the row is replaced (its text re-embedded).
// created_at is carried through so an edit keeps the row's original date (the
// server defaults it to now only when absent), rather than jumping it to today.
export interface CorpusEdit {
  key: string
  review: string
  reply: string
  app: string
  type: string
  rating: number
  store?: string
  lang?: string
  created_at?: string
}

/** Edit one corpus row in place (action=edit): re-embeds and upserts by key. */
export function dispatchCorpusEdit(record: CorpusEdit): Promise<void> {
  return dispatchWorkflow(
    { action: "edit", app_code: record.app, payload: JSON.stringify([record]), key: record.key },
    `edit corpus row ${record.key}`,
  )
}

/** Delete one corpus row by key (action=delete). */
export function dispatchCorpusDelete(app_code: string, key: string): Promise<void> {
  return dispatchWorkflow(
    { action: "delete", app_code, key },
    `delete corpus row ${key}`,
  )
}

// ---------------------------------------------------------------------------
// App registry (add / edit / pause / purge apps on R2 via app-registry.yml)
// ---------------------------------------------------------------------------

// The editable app fields the "Add app" / "Manage apps" forms collect. The
// server validates and normalizes these (appcode is immutable once created);
// `features` is a short free-text summary of the app.
export interface AppInput {
  appcode: string
  appname: string
  infisical_slug: string
  type: string
  autoreply: boolean
  features: string
}

/** Add a new app or edit an existing one (action=upsert). */
export function dispatchAppUpsert(app: AppInput): Promise<void> {
  return dispatchWorkflow(
    { action: "upsert", app_code: app.appcode, payload: JSON.stringify(app) },
    `upsert app ${app.appcode}`,
    REGISTRY_WORKFLOW,
  )
}

/** Pause (stop syncing) or re-activate an app (action=pause|activate). */
export function dispatchAppStatus(app_code: string, status: "active" | "paused"): Promise<void> {
  return dispatchWorkflow(
    { action: status === "paused" ? "pause" : "activate", app_code },
    `${status} app ${app_code}`,
    REGISTRY_WORKFLOW,
  )
}

/** Remove an app from the registry + delete its R2 data (action=delete). The
 * RAG corpus (vector DB) is left untouched. */
export function dispatchAppDelete(app_code: string): Promise<void> {
  return dispatchWorkflow(
    { action: "delete", app_code },
    `delete app ${app_code}`,
    REGISTRY_WORKFLOW,
  )
}

/**
 * Dispatch review-sync for one app to baseline it now (used right after ADDING an
 * app, so it records existing reviews as "seen" without waiting for the daily
 * cron). set-matrix polls apps.json, so this can fire before the app-registry
 * run has finished writing the app.
 */
export function dispatchBaselineSync(app_code: string): Promise<void> {
  return dispatchWorkflow({ app_code }, `baseline sync ${app_code}`, SYNC_WORKFLOW)
}
