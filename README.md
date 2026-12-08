# Store Reviews — Centralised Review System

Collects App Store + Google Play reviews for every app in the **R2 app registry**
(managed from the dashboard), drafts replies with **RAG + Codex**, publishes them
to a **web dashboard**, and sends approved replies back to the store. No server,
no database — **GitHub Actions + Cloudflare R2**.

## Documentation

| Doc | What it covers |
|---|---|
| **[review.md](review.md)** | **The one document to read.** Onboarding, day-to-day use, both workflows, how RAG works, state management, the architecture, secrets, troubleshooting. Start here. |
| [r2-path.md](r2-path.md) | Every R2 path (app registry, dashboard files, state, corpus pending, LanceDB) + the corpus columns. |
| [user-flow.md](user-flow.md) | Flow diagrams: the sync/auto-reply lifecycle, the dashboard, the corpus loop, and the app registry. |
| [prompt-examples.md](prompt-examples.md) | Worked examples of the reply-generation and auto-send judge prompts (real data). |
| [docs/review-api-responses.md](docs/review-api-responses.md) | App Store + Google Play API response shapes. |
| [AGENTS.md](AGENTS.md) · [CLAUDE.md](CLAUDE.md) | Repo conventions and the sealed-output rules. |

## Quick facts

- **Add an app:** from the dashboard's **Manage apps** (writes the R2 registry, `<DATA_PREFIX>/apps.json`) once its Infisical `/reviews` folder exists. Adding dispatches its baseline sync.
- **App registry, state, dashboard files, and corpus** all live on R2, not git — single-object writes use ETag conditional puts (merge/retry on conflict); the LanceDB corpus is single-writer.
- **Replies** go out via `reply-review.yml`; app add/edit/pause/delete via `app-registry.yml` — both dispatched from the dashboard (fine-grained PAT). One combined Slack message per run.
- **Tests:** `PYTHONPATH=scripts python3 -m unittest discover -s tests -v` (the workflow does not run them).

> [!NOTE]
> CI output is sealed: job logs and artifacts are encrypted to the repo key ([ADR 0014](https://github.com/Lascade-Co/actions/blob/main/docs/adr/0014-keep-the-runner-public-and-seal-private-output.md)).
> Read runs at https://ci.lascade.com/?repo=store-reviews; workflow rules: [docs/sealed-output.md](https://github.com/Lascade-Co/actions/blob/main/docs/sealed-output.md).
