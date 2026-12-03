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
  updated_at?: string | null
}

export interface IndexPayload {
  generated_at: string
  apps: AppSummary[]
}

// One row of the RAG corpus (a past review→reply example), as shown on the
// "View corpus" page. Mirrors scripts/common/corpus.py SNAPSHOT_COLUMNS,
// including the 1024-float embedding vector (the viewer has an inspector for it).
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
  model?: string
  // The embedding (BGE-M3, 1024-dim). Optional: older snapshots may omit it.
  vector?: number[]
}

export interface CorpusPayload {
  generated_at: string
  count: number
  rows: CorpusRow[]
}
