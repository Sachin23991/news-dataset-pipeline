# News Dataset Pipeline 📰

An automated news scraper that fetches articles from **281 verified RSS feeds** across **5 categories**, extracts full article text, deduplicates, rotates JSONL shards at 90 MB, and uploads them to **Hugging Face datasets** using GitHub Actions.

## 📋 Features

- **281 live-tested RSS sources** (tech 50, finance 55, education 36, entertainment 71, politics 69)
- **Full-text extraction** via `newspaper3k` with RSS-summary fallback (no more empty articles)
- **Concurrent fetching** — feeds and articles are fetched in parallel (configurable worker pools)
- **URL deduplication** — normalized URL hashes (tracking params stripped), persisted incrementally
- **Safe file rotation** — shards roll over at 90 MB; old shards are never deleted
- **Incremental Hugging Face uploads** — only shards touched in the current run are uploaded; failed uploads are retried automatically on the next run
- **Feed health tracking** — dead feeds are disabled after 3 failures and automatically retried after a 6-hour cooldown
- **Language filtering** — English by default (`ALLOWED_LANGUAGES=en`)
- **Auto-commits** data + state back to the repo (with rebase-before-push)

## 📊 Categories & Sources

| Category | Feeds | Example sources |
|---|---|---|
| 🔧 Tech | 50 | The Verge, Wired, TechCrunch, Ars Technica, The Register, Hacker News (The Hacker News), ZDNet, BleepingComputer, 9to5Google, InfoQ, … |
| 💰 Finance | 55 | Bloomberg Markets, FT, CNBC, MarketWatch, WSJ, Economist, Business Insider, CoinDesk, Cointelegraph, Fool, … |
| 📚 Education | 36 | EdSurge, Hechinger Report, The 74, Edutopia, Education Dive, MIT News, Nature, ScienceDaily, Science, Phys.org, … |
| 🎬 Entertainment | 71 | Variety, Deadline, Hollywood Reporter, EW, Rolling Stone, Billboard, Vulture, IGN, Polygon, PC Gamer, CBR, NPR Arts, … |
| 🏛️ Politics | 69 | BBC, The Guardian, NYT Politics, Washington Post, Politico, The Hill, Axios, CNN, Fox News, Al Jazeera, DW, Reuters alternatives, SCMP, … |

The exact list lives in [`scripts/feeds.py`](scripts/feeds.py). Re-verify feed health anytime:

```bash
python scripts/validate_feeds.py
```

## 🏗️ Project Structure

```
news-dataset-pipeline/
├── .github/workflows/news-scraper.yml   # GitHub Actions workflow
├── scripts/
│   ├── scraper.py                       # Main pipeline (fetch → extract → dedupe → rotate → upload)
│   ├── feeds.py                         # Curated RSS sources (281 feeds)
│   └── validate_feeds.py                # Feed health checker
├── data/                                # JSONL shards (committed to git + uploaded to HF)
├── state/
│   ├── seen_urls.txt                    # Append-only URL hashes for dedup
│   ├── feed_health.json                 # Per-feed failure/cooldown tracking
│   ├── pending_uploads.json             # Shards waiting for a retry upload
│   └── run_stats.json                   # Last run summary
├── main.py                              # Thin wrapper around scripts/scraper.py
├── requirements.txt
└── README.md
```

## 🚀 Usage

### Local

```bash
git clone https://github.com/Sachin23991/news-dataset-pipeline.git
cd news-dataset-pipeline
pip install -r requirements.txt

export HF_TOKEN="your_huggingface_token"

# Full run (fetch + extract + upload)
python scripts/scraper.py

# Local test without uploading
python scripts/scraper.py --dry-run --category tech --limit-feeds 3

# Skip full-article extraction (faster, uses RSS summaries)
python scripts/scraper.py --no-extract
```

CLI flags:

| Flag | Meaning |
|---|---|
| `--dry-run` / `--no-upload` | Save locally, skip Hugging Face upload |
| `--no-extract` | Skip `newspaper3k` extraction; use cleaned RSS summaries |
| `--category tech` | Process a single category (repeatable) |
| `--limit-feeds N` | Use only the first N feeds per category (testing) |

### GitHub Actions — every 5 minutes

GitHub throttles frequent `schedule` triggers, so the workflow uses a **self-sustaining loop**: each job runs for ~5h45m and executes a scrape every **5 minutes** (sleeping the remaining time between iterations). The workflow's cron is `*/5 * * * *`; the next scheduled run stays queued behind the `news-scraper` concurrency group and starts automatically the moment the current loop ends — giving continuous 5-minute updates without any external service.

To start it immediately: **Actions → News Dataset Pipeline (5-min loop) → Run workflow**.

Required secret: `HF_TOKEN` (Hugging Face write token) in **Settings → Secrets and variables → Actions**.

> Optional backup: if you ever want an external trigger, a cron service (e.g. cron-job.org) can POST to `https://api.github.com/repos/Sachin23991/news-dataset-pipeline/actions/workflows/news-scraper.yml/dispatches` with body `{"ref":"main"}` and header `Authorization: Bearer <fine-grained PAT with Actions:write>`.

## ⚙️ Configuration (environment variables)

| Variable | Default | Description |
|---|---|---|
| `HF_TOKEN` | — | Hugging Face write token (required for uploads) |
| `HF_USERNAME` | `Sachin21112004` | Hugging Face account |
| `HF_REPO_TEMPLATE` | `news-{category}-dataset` | Dataset repo name pattern |
| `MAX_FILE_SIZE_MB` | `90` | Shard rotation size |
| `MAX_ENTRIES_PER_FEED` | `25` | Max entries considered per feed per run |
| `MAX_NEW_PER_CATEGORY` | `800` | Cap on articles saved per category per run |
| `FEED_WORKERS` | `16` | Concurrent feed fetches |
| `EXTRACT_WORKERS` | `16` | Concurrent article extractions |
| `FEED_TIMEOUT` | `12` | Feed request timeout (seconds) |
| `ARTICLE_TIMEOUT` | `8` | Article request timeout (seconds) |
| `MAX_FEED_FAILURES` | `3` | Failures before a feed is temporarily disabled |
| `FEED_COOLDOWN_HOURS` | `6` | How long a failed feed stays disabled |
| `MIN_CONTENT_CHARS` | `80` | Minimum text length for a usable article |
| `MAX_CONTENT_CHARS` | `20000` | Maximum stored content length |
| `ALLOWED_LANGUAGES` | `en` | Comma-separated ISO codes; empty = allow all |
| `UPLOAD_TO_HF` | `1` | Set `0` to disable uploads |

## 📦 Generated Datasets

```
https://huggingface.co/datasets/Sachin21112004/news-tech-dataset
https://huggingface.co/datasets/Sachin21112004/news-finance-dataset
https://huggingface.co/datasets/Sachin21112004/news-education-dataset
https://huggingface.co/datasets/Sachin21112004/news-entertainment-dataset
https://huggingface.co/datasets/Sachin21112004/news-politics-dataset
```

## 📄 Data Format

Each line is a JSON object:

```json
{
  "title": "Article Title",
  "link": "https://example.com/article",
  "summary": "Cleaned RSS summary",
  "content": "Full article text (or cleaned summary when extraction is blocked)",
  "content_source": "full_text",
  "language": "en",
  "category": "tech",
  "source": "https://feeds.example.com/feed",
  "published": "2027-01-01T12:00:00+00:00",
  "fetched_at": "2027-01-01T14:30:00+00:00"
}
```

## 🗂️ Shard Rotation

- New categories start at `{category}_001.jsonl`.
- Legacy files `{category}.jsonl` (from the old pipeline) are treated as shard `001` and keep growing until they reach 90 MB.
- Once the active shard would exceed the limit, the next shard is created: `{category}_002.jsonl`, `{category}_003.jsonl`, …
- **Old shards are never deleted**; each new shard is uploaded to Hugging Face alongside the existing files.

## 🔐 Security Notes

- TLS verification is enabled (the old scraper disabled it).
- `HF_TOKEN` is stored only as a GitHub secret and never committed.
