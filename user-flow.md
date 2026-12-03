# User Flow — store-reviews

Flow diagrams of the whole system. Three views: the automated review→reply
lifecycle, the human operator's dashboard, and the corpus learning loop.

---

## 1. Automated sync + auto-reply (review → reply lifecycle)

```mermaid
flowchart TD
  CRON["Daily cron 02:00 IST / manual dispatch"] --> SM["set-matrix: read apps.json"]
  SM -->|"set-matrix fails"| STOP["no run"]
  SM --> CC["consolidate-corpus FIRST:<br/>fold pending human replies into corpus"]
  CC -->|"always() — failure never blocks sync"| F

  subgraph S1["sync — one parallel job per app (reads corpus)"]
    F["Fetch reviews: App Store + Play"] --> INIT{"First run for this app?"}
    INIT -->|yes| BASE["Baseline: mark all seen, post nothing"]
    INIT -->|no| NEW{"Any new reviews?"}
    NEW -->|no| NOP["nothing new"]
    NEW -->|yes| GATE{"RAG gate: 5+ similar human replies,<br/>same rating band + type?"}
    GATE -->|no| MANUAL["No draft → dashboard<br/>(human writes from scratch)"]
    GATE -->|yes| DRAFT["Codex drafts reply<br/>voice = retrieved examples"]
    DRAFT --> AR{"App opted into autoreply?"}
    AR -->|no| DASH["Draft shown on dashboard"]
    AR -->|yes| J{"Judge: safe to send unedited?"}
    J -->|FAIL| RG{"attempts left? (max 3)"}
    RG -->|yes| REGEN["Regenerate with the critique"] --> J
    RG -->|no| HOLD["Hold → dashboard draft"]
    J -->|"PASS but keyword-unsafe"| HOLD
    J -->|"judge / Codex outage"| HOLD
    J -->|"PASS + safe"| SEND{"Auto-send to store ok?"}
    SEND -->|yes| REPLIED["Replied<br/>(AI reply never seeds corpus)"]
    SEND -->|no| PEND["Stays pending → dashboard draft"]
  end

  BASE --> PUB
  NOP --> PUB
  MANUAL --> PUB
  DASH --> PUB
  HOLD --> PUB
  REPLIED --> PUB
  PEND --> PUB
  PUB["Publish app data to R2"] --> IDX["publish-index: build index.json"] --> SLACK["Slack: N new reviews + dashboard link"]
```

---

## 2. Operator dashboard

```mermaid
flowchart TD
  OP["Operator opens dashboard"] --> RAIL["Left rail from index.json<br/>(apps + unread badges)"]
  RAIL --> SEL["Select app → reviews from appcode.json"]
  SEL --> ACT{"What does the operator do?"}

  ACT -->|"Write / edit a reply, Send"| TOK{"GitHub token saved?"}
  TOK -->|no| TD["TokenDialog → verify → save in browser"] --> SENDR
  TOK -->|yes| SENDR["Dispatch reply-review (reply job)"]
  SENDR --> STORE["post_reply → send to store<br/>(create-or-replace, idempotent)"]
  STORE --> MARK["Mark replied, rebuild appcode.json<br/>(review leaves the dashboard)"]
  MARK --> HUMAN{"Operator wrote / edited it?"}
  HUMAN -->|"yes (is_human)"| PENDW["Write corpus pending file"]
  HUMAN -->|"no (accepted AI draft)"| ENDR["no seed (echo-chamber rule)"]

  ACT -->|"View corpus"| CV["CorpusView from corpus.json<br/>(search / filter / inspect vector)"]
  CV --> CACT{"Corpus action?"}
  CACT -->|"Feed examples"| FEED["feed → direct upsert"]
  CACT -->|"Edit row"| EDIT["edit → upsert by key<br/>(keeps original created_at)"]
  CACT -->|"Delete row"| DEL["delete → remove by key"]
  FEED --> SNAP["Re-publish corpus.json"]
  EDIT --> SNAP
  DEL --> SNAP

  PENDW --> LOOP["feeds the learning loop →"]
```

---

## 3. Corpus learning loop (who writes the vector table)

```mermaid
flowchart LR
  HR["Human reply (dashboard)"] --> PF["Pending file on R2<br/>corpus/pending/KEY.json"]
  PF --> CONS["Next run: consolidate-corpus (FIRST job)<br/>embed → upsert → delete pending"]
  FE["Feed / Edit (dashboard)"] --> UPS["Direct upsert by key"]
  DL["Delete row"] --> RM["Remove row"]
  CL["Clear"] --> DR["Drop whole table"]

  CONS --> TBL["LanceDB table on R2<br/>(single writer at a time)"]
  UPS --> TBL
  RM --> TBL
  DR --> TBL

  TBL --> RET["Retrieval during sync<br/>same-language → widen, band + type"]
  TBL --> SNAP2["corpus.json snapshot<br/>→ View corpus page"]
  RET --> GATE2["RAG gate for each new review"]
```

---

## Scenarios & cases covered

- **First run for an app** → baseline only, posts nothing; only reviews arriving *after* connection are shown.
- **No new reviews** → publish + (no) Slack, state advances.
- **Gate closed** (fewer than 5 similar human replies) → no AI draft, review goes to a human (whose reply later seeds the corpus).
- **Gate open, `autoreply: false`** → AI draft shown on dashboard for a human.
- **Gate open, `autoreply: true`** → vetting loop decides:
  - judge **PASS + keyword-safe** → **auto-sent**;
  - judge **FAIL** → regenerate with critique, up to **3** rounds; pass → send, else **held**;
  - judge **PASS but keyword-unsafe** (refund/money/date/promise) → **held**;
  - **judge or Codex outage** → **held** (fail-safe — never sends unsure).
- **Auto-send rejected by store** → review stays pending for a manual reply.
- **Echo-chamber rule** → only **human** replies seed the corpus; AI / auto-sent replies never do.
- **Operator reply** (single or Send-All batch) → posted to store, each isolated; human-written ones captured as pending.
- **No GitHub token** → TokenDialog prompts, verifies, retries the pending write; verify failure now shows an error.
- **Corpus edits** → feed (new seed) / edit (upsert by key, keeps date) / delete (by key) / clear (drop table); each re-publishes `corpus.json`.
- **Consolidation ordering** → runs **before** retrieval (no one-run lag) but `always()`-gated, so a corpus failure never blocks the core sync.
- **Concurrency** → one writer at a time on the LanceDB table (consolidate + feed/edit/clear/delete share the `corpus-consolidate` group); per-app sync vs reply guarded by `review-sync-<appcode>`.
- **Navigation** → viewing the corpus keeps the reviews app mounted (no lost drafts / duplicate-send); back-navigation never leaves the site.
