# R2 storage layout

Every object lives in one bucket (`R2_BUCKET`). Prefixes come from environment
variables (defaults noted). Review/reply **text** only ever lives on R2 — git
holds hashes and ids only.

## Layout

```
s3://<R2_BUCKET>/ r2 bucket = repo name
│
├── <R2_DATA_PREFIX>/                      ← dashboard review files (one per app)
│   ├── apps.json                             the app registry (source of truth for
│   │                                         which apps sync): each app's config
│   │                                         (appcode, name, infisical_slug, type,
│   │                                         autoreply, features, status). Managed
│   │                                         from the dashboard via app-registry.yml
│   │                                         (ETag conditional put). Repo apps.json
│   │                                         is only the initial seed/fallback.
│   ├── index.json                            the dashboard's app list + unread
│   │                                         badges (left rail); written by the
│   │                                         publish-index job after every sync
│   ├── corpus.json                           the "View corpus" snapshot — every
│   │                                         review→reply example (incl. vector);
│   │                                         written after each corpus write
│   ├── D1AS_D1IS.json                        Airlines70   — the pending-review list
│   ├── M4AS_M4IS.json                        Flight Deals    the dashboard reads &
│   ├── D1AF.json                             Flights70       the reply workflow updates
│   ├── D1AH.json                             Hotels70
│   ├── D1AC.json                             Rent80
│   ├── runs/                             ← per-app, per-run counts (transient)
│   │   └── <appcode>.json                   {run_id, new, auto, manual}; each app
│   │                                         writes its own; publish-index sums
│   │                                         this run's into one Slack message
│   └── state/                             ← review state (private bookkeeping)
│       ├── D1AS_D1IS/appstore.json           posted_ids, reviews map, baseline,
│       ├── D1AS_D1IS/playstore.json          reply flags/hashes — one object per
│       └── <appcode>/<provider>.json         app+provider, written with ETag
│                                             conditional puts (optimistic lock)
│
└── <R2_CORPUS_PREFIX>/   (default: "corpus")  ← the RAG corpus
    │
    ├── pending/                           ← human-reply capture (transient)
    │   ├── D1AS_D1IS__playstore__gp:AOqpTO….json
    │   ├── M4AS_M4IS__appstore__1234567890.json
    │   └── …                                 one file per human reply; written on
    │                                         send, deleted after consolidation
    │
    └── lancedb/                           ← the common vector DB (LanceDB dataset)
        └── replies.lance/                    the one "replies" table (all apps/types)
            ├── data/        *.lance             rows, columnar (key, vector, review,
            ├── _versions/                       reply, app, type, store, rating, …)
            └── _transactions/
```

## Path-by-path

| What | R2 path | Written by | Read by |
|---|---|---|---|
| **App registry** (source of truth) | `<R2_DATA_PREFIX>/apps.json` | `common/app_registry.py` via `app-registry.yml` (upsert/pause/activate/delete, ETag conditional put) | `resolve_matrix.py` (set-matrix), `publish_index.py`, `resolve_app.py` (reply), dashboard "Manage apps" |
| **Dashboard index** (app rail + badges) | `<R2_DATA_PREFIX>/index.json` | `publish_index.py` (`publish-index` job, after sync) | the dashboard (left rail) |
| **Corpus snapshot** (viewer) | `<R2_DATA_PREFIX>/corpus.json` | `corpus.publish_snapshot` (after `consolidate_corpus` + `corpus_action` feed/clear) | the dashboard "View corpus" page |
| **Dashboard review file** (per app) | `<R2_DATA_PREFIX>/<appcode>.json` | `publish.py` (sync run) + `post_reply.py` (on reply) | the dashboard; reply workflow |
| **Per-run summary** (per app) | `<R2_DATA_PREFIX>/runs/<appcode>.json` | `publish.write_run_summary` (each sync run, stamped with the GitHub run id) | `publish_index.py` — sums this run's into one combined Slack message |
| **Review state** (per app+provider) | `<R2_DATA_PREFIX>/state/<appcode>/<provider>.json` | `state_manager.save_state` / `prune_and_save` (ETag conditional put + merge-on-conflict) | `state_manager.load_state` (sync + reply) |
| **Corpus pending** (per human reply) | `<R2_CORPUS_PREFIX>/pending/<appcode>__<store>__<reviewId>.json` | `post_reply._capture_corpus` → `corpus.write_pending` | `consolidate_corpus.py`, then **deleted** on success |
| **Common vector DB** (LanceDB) | `<R2_CORPUS_PREFIX>/lancedb/` → table `replies.lance/` | `consolidate_corpus.py` → `corpus.upsert` | `rag.retrieve_examples` → `corpus.search` |

The pending `<key>` is `{appcode}__{store}__{reviewId}` (store = `playstore` or
`appstore`).

## LanceDB `replies` table columns

| Column | Type | Notes |
|---|---|---|
| `key` | string | `{appcode}__{store}__{reviewId}` — unique, upsert key |
| `vector` | fixed_size_list<float32>[1024] | embedding of the review (multilingual-e5-large, 1024-dim) |
| `review` | string | reviewer's text |
| `reply` | string | the human reply |
| `app` | string | appcode |
| `type` | string | `flight` \| `car` \| `hotel` — RAG filter |
| `store` | string | `playstore` \| `appstore` |
| `rating` | int32 | 1–5 |
| `lang` | string | reviewer language |
| `created_at` | string | ISO timestamp |
| `model` | string | embedding model id (e.g. `intfloat/multilingual-e5-large`) |

## Env vars

- `R2_BUCKET` — the bucket (all paths live here)
- `R2_DATA_PREFIX` — dashboard files prefix (required, no default)
- `R2_CORPUS_PREFIX` — corpus root (default `corpus`)
- `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_REGION` (default `auto`)

## Not on R2

- **State** used to live in git; it now lives on R2 (above). No git push, no CI
  App token, no `REPO_AGE_KEY` for state. Concurrent sync/reply writers are
  reconciled by ETag conditional puts + `merge_state`.
- **`apps.json`** → in the repo, not R2.
