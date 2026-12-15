export type Platform = "appstore" | "playstore"

export interface Review {
  platform: Platform
  review_id: string
  rating: number
  title: string | null
  body: string
  reviewer: string
  territory_or_language: string
  reviewed_at: string | null
  detected_at: string | null
  suggested_reply: string | null
  replied: boolean
  reply_text: string | null
  // True when the sync auto-sent the reply (simple positive review). Optional:
  // entries written before this feature won't carry it.
  auto_replied?: boolean
  // Auto-send vetting outcome (present only when the app has autoreply on and the
  // review cleared the RAG gate). vet_attempts = how many judge rounds it took;
  // vet_reason explains a hold / a send failure.
  vet_outcome?: "auto_sent" | "held" | "send_failed"
  vet_attempts?: number
  vet_reason?: string
  // Raw cause (verbatim) when no reply was drafted — RAG gate closed, or the
  // Codex error. Shown above the reply box so a human sees why. Optional.
  suggest_reason?: string | null
}

export interface AppDetails {
  appname: string
  appcode: string
  infisical_slug: string
}

export interface ReviewPayload {
  app_details: AppDetails
  generated_at: string
  reviews: Review[]
}

// One row in the dashboard-wide index (the left rail). Written by the
// publish-index workflow job after the per-app sync jobs finish, so the rail +
// its unread badges load in a SINGLE fetch — the per-app review files are then
// lazy-loaded only when an app is selected (WhatsApp-web style).
export interface AppSummary {
  appcode: string
  appname: string
  // Reviews still needing a human reply (auto-replied ones excluded): the badge.
  pending: number
  // "active" (synced) or "paused" (kept, not synced). Optional: index files
  // written before the registry feature won't carry it (default "active").
  status?: "active" | "paused"
  updated_at?: string | null
}

export interface IndexPayload {
  generated_at: string
  apps: AppSummary[]
}

// One app's full record in the R2 registry (apps.json), as the "Manage apps"
// page reads it. Mirrors scripts/common/app_registry.py. `features` is a short
// free-text summary of the app; appcode is immutable.
export interface AppConfig {
  appcode: string
  appname: string
  infisical_slug: string
  type: string
  autoreply: boolean
  features: string
  status: "active" | "paused"
  created_at?: string
  updated_at?: string
}

export interface AppsPayload {
  // The registry stamps updated_at; generated_at is accepted too so this shares
  // the generic snapshot loader (which labels its log with generated_at).
  updated_at?: string
  generated_at?: string
  apps: AppConfig[]
}

// One row of the RAG corpus (a past review→reply example), as shown on the
// "View corpus" page. Mirrors scripts/common/corpus.py SNAPSHOT_COLUMNS. The
// embedding vector is not included — the viewer doesn't show it (it lives in the
// LanceDB table, which is what retrieval queries).
export interface CorpusRow {
  key: string
  app: string
  type: string
  store: string
  rating: number
  lang: string
  review: string
  reply: string
  created_at: string
}

export interface CorpusPayload {
  generated_at: string
  count: number
  rows: CorpusRow[]
}
