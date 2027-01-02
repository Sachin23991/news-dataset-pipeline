# Reliable 5-minute runs (external trigger)

GitHub throttles frequent `schedule` triggers on public repos (observed gaps of several hours even with `*/15`). The workflows keep `cron: '*/15 * * * *'` as a best-effort fallback, but to get **a completed run every 15 minutes** you need an external trigger that calls GitHub's `workflow_dispatch` API.

Both workflows are designed for this: each run is a single short job (~30–90 seconds) that completes and shows green, and the concurrency group prevents overlapping runs.

# Self-chaining every ~15 minutes (easiest — no external service)

Both workflows can schedule their own next run ~15 minutes later using a **fine-grained GitHub PAT** stored as a repository secret named `PAT_TOKEN`:

1. GitHub → Settings → Developer settings → **Fine-grained tokens** → Generate new token
2. Repository access: select `Sachin23991/news-dataset-pipeline` and `Sachin23991/dreamflow-rag-updater`
3. Permissions: **Actions → Read and write** (required for `workflow_dispatch`)
4. Copy the token (`github_pat_...`)
5. In **each** repo: Settings → Secrets and variables → Actions → New repository secret → name `PAT_TOKEN`, value = the token
6. Open Actions → select the workflow → **Run workflow** once to start the chain

How it works: each run does its work, then waits until 5 minutes have elapsed since the run started, and calls the GitHub API to dispatch the next run of the same workflow. The run completes normally (total ~15 minutes, most of it sleeping), and the next run starts immediately. If `PAT_TOKEN` is not set, the workflow logs a warning and falls back to the `*/5` cron (which GitHub throttles).

> Note: the default `GITHUB_TOKEN` cannot be used for this — GitHub deliberately ignores events created by `GITHUB_TOKEN` to prevent recursive workflow runs. That is why a PAT is needed.

---

You need a GitHub **fine-grained personal access token (PAT)**:
1. GitHub → Settings → Developer settings → Fine-grained tokens → Generate new token
2. Repository access: only `Sachin23991/news-dataset-pipeline` and `Sachin23991/dreamflow-rag-updater`
3. Permissions: **Actions → Read and write** (this is required for `workflow_dispatch`)
4. Copy the token (`github_pat_...`)

---

## Option B — Cloudflare Worker (free, reliable, recommended)

Create a Worker at [dash.cloudflare.com](https://dash.cloudflare.com) → Workers & Pages → Create → Worker, paste this code, and set the `GITHUB_TOKEN` secret in Worker Settings → Variables:

```js
export default {
  async scheduled(event, env, ctx) {
    const repos = [
      { repo: "Sachin23991/news-dataset-pipeline", workflow: "news-scraper.yml" },
      { repo: "Sachin23991/dreamflow-rag-updater", workflow: "update_rag.yml" },
    ];
    for (const { repo, workflow } of repos) {
      const res = await fetch(
        `https://api.github.com/repos/${repo}/actions/workflows/${workflow}/dispatches`,
        {
          method: "POST",
          headers: {
            Authorization: `Bearer ${env.GITHUB_TOKEN}`,
            Accept: "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "rag-news-cron",
          },
          body: JSON.stringify({ ref: "main" }),
        }
      );
      console.log(repo, res.status);
    }
  },
};
```

Add the trigger in the Worker settings (or `wrangler.toml`):

```toml
name = "news-rag-cron"
main = "worker.js"
compatibility_date = "2027-01-01"

[triggers]
crons = ["*/15 * * * *"]
```

Deploy, and every 15 minutes it dispatches both workflows. (You can also split into two Workers if you only want the news one.)

---

## Option C — cron-job.org (no code, free)

1. Sign up at [cron-job.org](https://cron-job.org) → Create cronjob
2. **URL**: `https://api.github.com/repos/Sachin23991/news-dataset-pipeline/actions/workflows/news-scraper.yml/dispatches`
3. **Schedule**: every 15 minutes
4. **Advanced → Headers** (add all three):
   - `Authorization: Bearer github_pat_...`
   - `Accept: application/vnd.github+json`
   - `Content-Type: application/json`
5. **Request method**: `POST`
6. **Request body**: `{"ref":"main"}`
7. Save. Repeat with URL for the RAG workflow:
   `https://api.github.com/repos/Sachin23991/dreamflow-rag-updater/actions/workflows/update_rag.yml/dispatches`

cron-job.org shows the HTTP status of each trigger — `204` means the workflow was successfully queued.

---

## Verify

- GitHub repo → **Actions**: you should see a new run every ~15 minutes, each completing in about a minute.
- If the trigger returns `403`, the PAT is missing **Actions: Read and write**.
- If it returns `404`, check the repo/workflow filename and that the PAT has access to that repo.
