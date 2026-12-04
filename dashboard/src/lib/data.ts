import type { AppsPayload, CorpusPayload, IndexPayload, ReviewPayload } from "./types"

// Where the per-app data files live (R2 public base URL incl. the random
// prefix). This is public information — it ships inside the JS bundle either
// way — so the production URL is hardcoded as the default; VITE_DATA_BASE_URL
// can still override it, and dev builds (npm run dev) use the bundled sample
// data unless overridden.
const PROD_DATA_BASE_URL = "https://store-reviews.lascadian.com/fa880a0ed915c24a2a73"
// Dev default "/r2" is a Vite dev-server proxy to the real R2 domain (see
// vite.config.ts) — local dev shows REAL data without any CORS involvement.
// Use VITE_DATA_BASE_URL=/sample-data with ?app=demo for offline sample data.
const DATA_BASE_URL: string =
  import.meta.env.VITE_DATA_BASE_URL ||
  (import.meta.env.DEV ? "/r2" : PROD_DATA_BASE_URL)

/** Parse the plain-JSON payload and validate its shape. */
function decodePayload(blob: string): ReviewPayload {
  const parsed = JSON.parse(blob)
  if (!parsed || !Array.isArray(parsed.reviews)) {
    throw new Error("Data file has an unexpected shape")
  }
  return parsed as ReviewPayload
}

/**
 * Fetch a cache-busted public JSON snapshot that may not exist yet. Shared by the
 * index and corpus loaders — identical flow: CORS-aware fetch, then 404 or an
 * HTML SPA-fallback both mean "not published yet" (→ null), then a shape check.
 * `tag` labels the console lines; `validate` is a type guard; `describe` renders
 * the loaded-count log line.
 */
async function fetchSnapshot<T extends { generated_at?: string; updated_at?: string }>(
  file: string,
  tag: string,
  validate: (parsed: unknown) => parsed is T,
  describe: (value: T) => string,
  missingNote: string,
): Promise<T | null> {
  const url = `${DATA_BASE_URL}/${file}?t=${Date.now()}`
  console.info(`[${tag}] request: GET ${url}`)
  let res: Response
  try {
    res = await fetch(url)
  } catch (err) {
    console.error(`[${tag}] fetch was BLOCKED before reaching the server (likely CORS or offline).`, err)
    throw new Error(`Could not reach the ${tag} data (likely CORS not configured — see browser console)`)
  }
  if (res.status === 404) {
    console.warn(`[${tag}] 404 — no ${file} yet at ${url}. ${missingNote}`)
    return null
  }
  if (!res.ok) {
    throw new Error(`Could not load the ${tag} (HTTP ${res.status})`)
  }
  const body = await res.text()
  if (body.trimStart().startsWith("<")) {
    console.warn(`[${tag}] received HTML instead of JSON — treating as missing.`)
    return null
  }
  const parsed: unknown = JSON.parse(body)
  if (!validate(parsed)) {
    throw new Error(`The ${tag} file has an unexpected shape`)
  }
  // Most snapshots stamp generated_at; the app registry stamps updated_at — log
  // whichever is present so the line isn't "generated_at=undefined".
  console.info(`[${tag}] loaded ${describe(parsed)}, as-of=${parsed.generated_at ?? parsed.updated_at ?? "unknown"}`)
  return parsed
}

/**
 * Fetch the dashboard-wide index (left rail + unread badges) in one request.
 * Returns null when it does not exist yet (404) — e.g. before the publish-index
 * job has ever run — so the caller can fall back to a single app from ?app=.
 */
export function fetchIndex(): Promise<IndexPayload | null> {
  return fetchSnapshot(
    "index.json",
    "index",
    (p): p is IndexPayload => !!p && Array.isArray((p as IndexPayload).apps),
    (v) => `${v.apps.length} app(s)`,
    "Falling back to single-app mode (?app=).",
  )
}

/**
 * Fetch the RAG corpus snapshot (every stored review→reply example) for the
 * "View corpus" page. Returns null when it doesn't exist yet (404) — e.g. before
 * the first consolidation/feed ever ran.
 */
export function fetchCorpus(): Promise<CorpusPayload | null> {
  return fetchSnapshot(
    "corpus.json",
    "corpus",
    (p): p is CorpusPayload => !!p && Array.isArray((p as CorpusPayload).rows),
    (v) => `${v.rows.length} row(s)`,
    "The corpus may be empty or never consolidated.",
  )
}

/**
 * Fetch the app registry (apps.json on R2) — the full editable records for the
 * "Manage apps" page. Returns null when it doesn't exist yet (404) — e.g. before
 * the first registry write migrated the repo seed onto R2 — so the caller can
 * fall back to the rail's index (which always has appcode/appname/status).
 */
export function fetchApps(): Promise<AppsPayload | null> {
  return fetchSnapshot(
    "apps.json",
    "apps",
    (p): p is AppsPayload => !!p && Array.isArray((p as AppsPayload).apps),
    (v) => `${v.apps.length} app(s)`,
    "No registry on R2 yet — add an app to create it.",
  )
}

/** Fetch an app's pending-reviews file. Cache-busted so updates show instantly. */
export async function fetchReviews(slug: string): Promise<ReviewPayload> {
  const url = `${DATA_BASE_URL}/${encodeURIComponent(slug)}.json?t=${Date.now()}`
  console.info(`[reviews] data base URL: ${DATA_BASE_URL}` +
    (import.meta.env.VITE_DATA_BASE_URL ? " (from VITE_DATA_BASE_URL)" : import.meta.env.DEV ? " (dev fallback: bundled sample data)" : " (built-in production URL)"))

  const pageOrigin = window.location.origin
  const dataOrigin = new URL(url, window.location.href).origin
  console.info(`[reviews] page origin:  ${pageOrigin}`)
  console.info(`[reviews] data origin:  ${dataOrigin}`)
  console.info(`[reviews] cross-origin: ${pageOrigin !== dataOrigin} ${pageOrigin !== dataOrigin ? "→ browser will require a CORS header on the response" : "→ same origin, no CORS involved"}`)
  console.info(`[reviews] request: GET ${url}`)
  const startedAt = performance.now()

  let res: Response
  try {
    res = await fetch(url)
  } catch (err) {
    // fetch() rejects only on network-level failure — for a URL that works in
    // curl/address bar, this almost always means the bucket has NO CORS policy
    // allowing this site's origin.
    console.error("[reviews] fetch was BLOCKED before reaching the server.", err)
    console.error(`[reviews] likely cause: missing CORS policy on the data domain for origin ${window.location.origin} — ask the backend team to allow GET from this origin. (Other causes: offline, DNS.)`)
    throw new Error("Could not reach the review data (likely CORS not configured — see browser console)")
  }

  console.info(`[reviews] response: HTTP ${res.status} in ${Math.round(performance.now() - startedAt)}ms (type: ${res.type})`)
  const headerLines: string[] = []
  res.headers.forEach((value, key) => headerLines.push(`    ${key}: ${value}`))
  console.info(`[reviews] response headers visible to JS:\n${headerLines.join("\n") || "    (none)"}`)
  const acao = res.headers.get("access-control-allow-origin")
  console.info(`[reviews] access-control-allow-origin: ${acao ?? "(absent)"} ${acao ? "✓ CORS grants access" : ""}`)
  if (res.status === 404) {
    console.error(`[reviews] 404 — no object at this path. Check: (a) appcode "${slug}" matches an appcode in apps.json exactly, (b) the prefix in VITE_DATA_BASE_URL matches the workflow's R2_DATA_PREFIX, (c) the sync workflow has run at least once for this app.`)
    throw new Error(`No review data found for app "${slug}"`)
  }
  if (!res.ok) {
    console.error(`[reviews] unexpected HTTP ${res.status} from data host`)
    throw new Error(`Could not load review data (HTTP ${res.status})`)
  }

  const body = await res.text()
  const contentType = res.headers.get("content-type") ?? "(unknown)"
  if (body.trimStart().startsWith("<")) {
    console.error(`[reviews] received HTML instead of JSON (content-type: ${contentType}) — the path does not exist on this server and its SPA fallback returned the app page. Check the data base URL and that the file exists.`)
    throw new Error("Data path returned a web page instead of JSON (wrong path or file missing)")
  }
  try {
    const payload = decodePayload(body)
    console.info(`[reviews] loaded ${payload.reviews.length} pending review(s), generated_at=${payload.generated_at}`)
    return payload
  } catch (err) {
    console.error("[reviews] file fetched but could not be parsed as the expected JSON shape.", err)
    console.error(`[reviews] first 200 chars of body: ${body.slice(0, 200)}`)
    throw new Error("Review data file is malformed (see browser console)")
  }
}
