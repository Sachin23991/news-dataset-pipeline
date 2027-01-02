#!/usr/bin/env python3
"""
News Dataset Pipeline - Production scraper.

Fetches articles from curated RSS feeds, extracts full text, deduplicates,
rotates JSONL shards at a size limit and uploads changed shards to Hugging Face.

Design goals:
- High throughput: concurrent feed fetching + concurrent article extraction
- No data loss: shards are rotated, never deleted
- Idempotent: URL dedup state is persisted incrementally
- Resilient: per-feed health tracking with automatic recovery/cooldown
- Incremental uploads: only shards touched in this run are uploaded
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import feedparser
import requests
from bs4 import BeautifulSoup
from dateutil import parser as date_parser
from langdetect import LangDetectException, detect
from newspaper import Article

# Allow both `python scripts/scraper.py` and `python -m scripts.scraper`
try:
    from feeds import CATEGORIES, NEWS_SOURCES
except ImportError:  # pragma: no cover
    from scripts.feeds import CATEGORIES, NEWS_SOURCES

LOG = logging.getLogger("news-scraper")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 NewsDatasetPipeline/2.0"
)

TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "dclid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "ref",
    "ref_src",
    "cmpid",
    "guccounter",
    "smid",
}


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


@dataclass
class Config:
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "data")))
    state_dir: Path = field(default_factory=lambda: Path(os.getenv("STATE_DIR", "state")))
    hf_token: str | None = field(default_factory=lambda: os.getenv("HF_TOKEN"))
    hf_username: str = field(default_factory=lambda: os.getenv("HF_USERNAME", "Sachin21112004"))
    hf_repo_template: str = field(
        default_factory=lambda: os.getenv("HF_REPO_TEMPLATE", "news-{category}-dataset")
    )
    max_file_size_bytes: int = field(
        default_factory=lambda: _env_int("MAX_FILE_SIZE_MB", 90) * 1024 * 1024
    )
    max_entries_per_feed: int = field(default_factory=lambda: _env_int("MAX_ENTRIES_PER_FEED", 25))
    max_new_per_category: int = field(default_factory=lambda: _env_int("MAX_NEW_PER_CATEGORY", 800))
    feed_workers: int = field(default_factory=lambda: _env_int("FEED_WORKERS", 16))
    extract_workers: int = field(default_factory=lambda: _env_int("EXTRACT_WORKERS", 16))
    feed_timeout: float = field(default_factory=lambda: _env_float("FEED_TIMEOUT", 12.0))
    article_timeout: float = field(default_factory=lambda: _env_float("ARTICLE_TIMEOUT", 8.0))
    max_feed_failures: int = field(default_factory=lambda: _env_int("MAX_FEED_FAILURES", 3))
    feed_cooldown_hours: float = field(default_factory=lambda: _env_float("FEED_COOLDOWN_HOURS", 6.0))
    min_content_chars: int = field(default_factory=lambda: _env_int("MIN_CONTENT_CHARS", 80))
    max_content_chars: int = field(default_factory=lambda: _env_int("MAX_CONTENT_CHARS", 20000))
    allowed_languages: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            x.strip().lower()
            for x in os.getenv("ALLOWED_LANGUAGES", "en").split(",")
            if x.strip()
        )
    )
    upload: bool = field(
        default_factory=lambda: os.getenv("UPLOAD_TO_HF", "1") not in ("0", "false", "False")
    )
    dry_run: bool = False
    extract_content: bool = True
    categories: tuple[str, ...] = ()


# --------------------------------------------------------------------------- #
# Small utilities
# --------------------------------------------------------------------------- #


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def normalize_url(url: str) -> str:
    """Canonicalise a URL for dedup: drop tracking params, fragments, trailing slash."""
    try:
        parts = urlparse(url.strip())
    except ValueError:
        return url.strip()
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    path = parts.path.rstrip("/") or "/"
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    default_port = 443 if scheme == "https" else 80
    netloc = host if parts.port in (None, default_port) else f"{host}:{parts.port}"
    return urlunparse((scheme, netloc, path, parts.params, urlencode(query), ""))


_WHITESPACE_RE = re.compile(r"\s+")


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    return _WHITESPACE_RE.sub(" ", html.unescape(value)).strip()


def clean_html(raw: str | None) -> str:
    """Convert an HTML fragment into plain text."""
    if not raw:
        return ""
    if "<" not in raw and "&" not in raw:
        return _WHITESPACE_RE.sub(" ", raw).strip()
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return _WHITESPACE_RE.sub(" ", soup.get_text(" ")).strip()


def parse_published(entry: Any) -> str:
    """Return an ISO-8601 timestamp from a feedparser entry when possible."""
    for key in ("published_parsed", "updated_parsed"):
        parsed = entry.get(key) if hasattr(entry, "get") else None
        if parsed:
            try:
                return to_iso(datetime(*parsed[:6], tzinfo=timezone.utc))
            except (TypeError, ValueError):
                pass
    for key in ("published", "updated"):
        raw = entry.get(key) if hasattr(entry, "get") else None
        if raw:
            try:
                dt = date_parser.parse(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return to_iso(dt.astimezone(timezone.utc))
            except (ValueError, OverflowError, TypeError):
                continue
    return ""


def save_json_atomic(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# State: seen URLs + feed health + pending uploads
# --------------------------------------------------------------------------- #


def load_seen_urls(state_dir: Path) -> set[str]:
    """Load seen URL hashes, migrating the legacy JSON list to append-friendly text."""
    txt_path = state_dir / "seen_urls.txt"
    json_path = state_dir / "seen_urls.json"
    seen: set[str] = set()

    if txt_path.exists():
        with open(txt_path, "r", encoding="utf-8") as fh:
            seen = {line.strip() for line in fh if line.strip()}
        return seen

    if json_path.exists():
        try:
            with open(json_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, list):
                seen = {str(x).strip() for x in data if str(x).strip()}
        except (json.JSONDecodeError, OSError) as exc:
            LOG.warning("Could not read legacy %s: %s", json_path, exc)
            seen = set()
        # Persist as line-delimited file so future runs only append new hashes.
        state_dir.mkdir(parents=True, exist_ok=True)
        with open(txt_path, "w", encoding="utf-8") as fh:
            for h in sorted(seen):
                fh.write(h + "\n")
        try:
            json_path.unlink()
        except OSError:
            pass
        LOG.info("Migrated %d seen URLs to %s", len(seen), txt_path)
    return seen


def append_seen_urls(state_dir: Path, hashes: Iterable[str]) -> None:
    hashes = [h for h in hashes if h]
    if not hashes:
        return
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / "seen_urls.txt", "a", encoding="utf-8") as fh:
        for h in hashes:
            fh.write(h + "\n")


def load_feed_health(state_dir: Path) -> dict[str, dict[str, Any]]:
    path = state_dir / "feed_health.json"
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    health: dict[str, dict[str, Any]] = {}
    for url, value in raw.items():
        if isinstance(value, dict):
            health[url] = value
        elif isinstance(value, (int, float)):  # legacy format: {url: failure_count}
            health[url] = {"failures": int(value), "last_error": "legacy", "last_failure": ""}
    return health


def is_feed_disabled(health: dict[str, dict[str, Any]], url: str, now: datetime) -> bool:
    entry = health.get(url)
    if not entry:
        return False
    until = entry.get("disabled_until")
    if not until:
        return False
    try:
        return date_parser.parse(until) > now
    except (ValueError, TypeError, OverflowError):
        return False


def record_feed_success(health: dict[str, dict[str, Any]], url: str, now: datetime) -> None:
    health[url] = {
        "failures": 0,
        "last_error": "",
        "last_failure": health.get(url, {}).get("last_failure", ""),
        "last_success": to_iso(now),
        "disabled_until": "",
    }


def record_feed_failure(
    health: dict[str, dict[str, Any]], url: str, error: str, cfg: Config, now: datetime
) -> None:
    prev = health.get(url, {})
    failures = int(prev.get("failures", 0)) + 1
    disabled_until = ""
    if failures >= cfg.max_feed_failures:
        disabled_until = to_iso(now + timedelta(hours=cfg.feed_cooldown_hours))
    health[url] = {
        "failures": failures,
        "last_error": error[:200],
        "last_failure": to_iso(now),
        "last_success": prev.get("last_success", ""),
        "disabled_until": disabled_until,
    }


def load_pending_uploads(state_dir: Path) -> dict[str, list[str]]:
    path = state_dir / "pending_uploads.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): list(v) for k, v in data.items() if isinstance(v, list)}
    except (json.JSONDecodeError, OSError):
        return {}


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #


def http_headers() -> dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
    }


def fetch_feed(url: str, cfg: Config) -> list[dict[str, Any]]:
    """Download and parse one RSS/Atom feed. Raises on HTTP or parse failure."""
    resp = requests.get(url, timeout=cfg.feed_timeout, headers=http_headers())
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}")
    feed = feedparser.parse(resp.content)
    entries = list(feed.entries or [])
    if not entries:
        raise RuntimeError(f"no entries (bozo={bool(feed.bozo)})")
    out: list[dict[str, Any]] = []
    for e in entries[: cfg.max_entries_per_feed]:
        link = clean_text(e.get("link", ""))
        title = clean_text(e.get("title", ""))
        if not link or not title:
            continue
        content = e.get("content")
        content_value = ""
        if isinstance(content, list) and content:
            first = content[0]
            if isinstance(first, dict):
                content_value = first.get("value", "") or ""
        out.append(
            {
                "title": title,
                "link": link,
                "summary": e.get("summary", "") or e.get("description", "") or "",
                "content_encoded": content_value,
                "published": parse_published(e),
            }
        )
    return out


def fetch_category_feeds(
    category: str,
    sources: list[str],
    health: dict[str, dict[str, Any]],
    cfg: Config,
    now: datetime,
) -> tuple[list[tuple[str, list[dict[str, Any]]]], int, int]:
    """Fetch all feeds for a category concurrently.

    Returns ([(feed_url, entries), ...], failed_count, skipped_count).
    """
    active_sources = [u for u in sources if not is_feed_disabled(health, u, now)]
    skipped = len(sources) - len(active_sources)
    results: list[tuple[str, list[dict[str, Any]]]] = []
    failed = 0

    def worker(url: str) -> tuple[str, list[dict[str, Any]] | None, str]:
        try:
            return url, fetch_feed(url, cfg), ""
        except Exception as exc:  # noqa: BLE001 - one bad feed must not kill the run
            return url, None, f"{type(exc).__name__}: {exc}"

    with ThreadPoolExecutor(max_workers=max(1, cfg.feed_workers)) as pool:
        for url, entries, error in pool.map(worker, active_sources):
            if entries is None:
                failed += 1
                record_feed_failure(health, url, error, cfg, now)
                LOG.warning("  feed failed [%s] %s (%s)", category, url, error)
            else:
                record_feed_success(health, url, now)
                results.append((url, entries))
    return results, failed, skipped


def extract_article_text(link: str, cfg: Config) -> str:
    """Download an article page and extract its main text. Returns '' on failure."""
    try:
        resp = requests.get(link, timeout=cfg.article_timeout, headers=http_headers())
        if resp.status_code >= 400:
            return ""
        article = Article(link)
        article.set_html(resp.text)
        article.parse()
        text = clean_text(article.text)
        if len(text) < cfg.min_content_chars:
            return ""
        return text[: cfg.max_content_chars]
    except Exception:  # noqa: BLE001 - extraction is best effort
        return ""


def detect_language(text: str) -> str:
    try:
        return detect(text[:2000])
    except (LangDetectException, Exception):  # noqa: BLE001
        return "unknown"


def unseen_entries(
    entries: list[dict[str, Any]], seen: set[str], seen_this_run: set[str]
) -> list[dict[str, Any]]:
    """Return entries whose URL has not been seen before."""
    out: list[dict[str, Any]] = []
    for entry in entries:
        link = entry["link"]
        norm = normalize_url(link)
        raw_h = url_hash(link)
        norm_h = url_hash(norm)
        if raw_h in seen or norm_h in seen or norm_h in seen_this_run:
            continue
        seen_this_run.add(norm_h)
        out.append(entry)
    return out


def build_articles(
    category: str, feed_url: str, entries: list[dict[str, Any]], cfg: Config
) -> list[dict[str, Any]]:
    """Extract and build article records for a list of candidate entries."""
    if not entries:
        return []
    if cfg.extract_content:
        with ThreadPoolExecutor(max_workers=max(1, cfg.extract_workers)) as pool:
            texts = list(pool.map(lambda e: extract_article_text(e["link"], cfg), entries))
    else:
        texts = ["" for _ in entries]

    articles: list[dict[str, Any]] = []
    for entry, full_text in zip(entries, texts):
        summary = clean_html(entry.get("summary") or entry.get("content_encoded") or "")
        if not summary:
            summary = clean_html(entry.get("content_encoded", ""))
        content = full_text or summary
        if len(content) < cfg.min_content_chars and len(summary) < cfg.min_content_chars:
            continue

        language = detect_language(f"{entry['title']} {content[:1500]}")
        if cfg.allowed_languages and language not in ("unknown", *cfg.allowed_languages):
            continue

        articles.append(
            {
                "title": entry["title"],
                "link": entry["link"],
                "summary": summary[: cfg.max_content_chars],
                "content": content,
                "content_source": "full_text" if full_text else "rss_summary",
                "language": language,
                "category": category,
                "source": feed_url,
                "published": entry.get("published", ""),
                "fetched_at": to_iso(utcnow()),
            }
        )
    return articles


def process_candidates(
    category: str,
    feed_url: str,
    entries: list[dict[str, Any]],
    seen: set[str],
    seen_this_run: set[str],
    cfg: Config,
) -> list[dict[str, Any]]:
    """Extract and build article records for unseen entries of one feed."""
    candidates = unseen_entries(entries, seen, seen_this_run)
    return build_articles(category, feed_url, candidates, cfg)


def interleave_batches(batches: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Round-robin merge so a per-category cap is shared fairly between feeds."""
    out: list[dict[str, Any]] = []
    idx = 0
    while True:
        added = False
        for batch in batches:
            if idx < len(batch):
                out.append(batch[idx])
                added = True
        if not added:
            return out
        idx += 1


# --------------------------------------------------------------------------- #
# Sharded JSONL storage with rotation
# --------------------------------------------------------------------------- #


_SHARD_RE = re.compile(r"^(?P<cat>.+)_(?P<num>\d{3,})\.jsonl$")


def list_category_shards(data_dir: Path, category: str) -> list[tuple[int, Path]]:
    """Return [(shard_number, path)] for a category.

    Legacy files named ``{category}.jsonl`` count as shard 1.
    """
    if not data_dir.exists():
        return []
    shards: dict[int, Path] = {}
    legacy = data_dir / f"{category}.jsonl"
    if legacy.exists():
        shards[1] = legacy
    for path in data_dir.glob(f"{category}_*.jsonl"):
        m = _SHARD_RE.match(path.name)
        if m and m.group("cat") == category:
            shards[int(m.group("num"))] = path
    return sorted(shards.items())


def next_shard_path(data_dir: Path, category: str, current_number: int) -> tuple[int, Path]:
    """Pick the path for a new shard, skipping numbers already taken."""
    existing = {num for num, _ in list_category_shards(data_dir, category)}
    num = max([current_number, *existing]) + 1 if existing else current_number
    path = data_dir / f"{category}_{num:03d}.jsonl"
    while path.exists():  # extremely defensive
        num += 1
        path = data_dir / f"{category}_{num:03d}.jsonl"
    return num, path


def write_articles_to_shards(
    data_dir: Path, category: str, articles: list[dict[str, Any]], cfg: Config
) -> list[Path]:
    """Append articles to the active shard, rotating when the size limit is hit."""
    if not articles:
        return []
    data_dir.mkdir(parents=True, exist_ok=True)
    shards = list_category_shards(data_dir, category)
    if shards:
        current_num, current_path = shards[-1]
    else:
        current_num, current_path = 1, data_dir / f"{category}_001.jsonl"

    touched: list[Path] = []
    current_size = current_path.stat().st_size if current_path.exists() else 0

    def ensure_current() -> None:
        if current_path not in touched:
            touched.append(current_path)
        if not current_path.exists():
            current_path.touch()

    for article in articles:
        line = (json.dumps(article, ensure_ascii=False) + "\n").encode("utf-8")
        if current_size and current_size + len(line) > cfg.max_file_size_bytes:
            current_num, current_path = next_shard_path(data_dir, category, current_num)
            current_size = 0
        ensure_current()
        with open(current_path, "ab") as fh:
            fh.write(line)
        current_size += len(line)
    return touched


# --------------------------------------------------------------------------- #
# Hugging Face upload
# --------------------------------------------------------------------------- #


class HFUploader:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._api = None
        self._ensured: set[str] = set()

    def _get_api(self):
        if self._api is None:
            from huggingface_hub import HfApi

            self._api = HfApi(token=self.cfg.hf_token)
        return self._api

    def repo_id(self, category: str) -> str:
        return f"{self.cfg.hf_username}/{self.cfg.hf_repo_template.format(category=category)}"

    def ensure_repo(self, category: str) -> str:
        repo_id = self.repo_id(category)
        if repo_id in self._ensured:
            return repo_id
        from huggingface_hub import create_repo

        create_repo(repo_id, repo_type="dataset", exist_ok=True, token=self.cfg.hf_token)
        self._ensured.add(repo_id)
        return repo_id

    def upload_file(self, category: str, path: Path) -> bool:
        if not self.cfg.hf_token:
            LOG.error("HF_TOKEN is not set; cannot upload %s", path.name)
            return False
        last_error = ""
        for attempt in range(1, 4):
            try:
                repo_id = self.ensure_repo(category)
                api = self._get_api()
                api.upload_file(
                    path_or_fileobj=str(path),
                    path_in_repo=path.name,
                    repo_id=repo_id,
                    repo_type="dataset",
                    token=self.cfg.hf_token,
                )
                LOG.info("  uploaded %s -> %s", path.name, repo_id)
                return True
            except Exception as exc:  # noqa: BLE001 - retried below
                last_error = f"{type(exc).__name__}: {exc}"
                LOG.warning("  upload attempt %d failed for %s: %s", attempt, path.name, last_error)
                time.sleep(min(2**attempt, 8))
        LOG.error("  upload permanently failed for %s: %s", path.name, last_error)
        return False


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #


def process_category(
    category: str,
    sources: list[str],
    cfg: Config,
    seen: set[str],
    health: dict[str, dict[str, Any]],
    pending: dict[str, list[str]],
    uploader: HFUploader | None,
) -> dict[str, Any]:
    now = utcnow()
    LOG.info("=== %s: %d configured feeds ===", category.upper(), len(sources))
    feed_results, failed, skipped = fetch_category_feeds(category, sources, health, cfg, now)

    seen_this_run: set[str] = set()
    per_feed_candidates: list[list[tuple[str, dict[str, Any]]]] = []
    total_candidates = 0
    for feed_url, entries in feed_results:
        fresh = unseen_entries(entries, seen, seen_this_run)
        total_candidates += len(fresh)
        if fresh:
            per_feed_candidates.append([(feed_url, e) for e in fresh])

    # Cap the number of articles we actually download/extract per run so the
    # job stays fast; the remainder is picked up on the next run.
    flat_candidates = interleave_batches(per_feed_candidates)[: cfg.max_new_per_category]
    deferred = max(0, total_candidates - len(flat_candidates))

    per_feed_articles: list[list[dict[str, Any]]] = []
    for feed_url in dict.fromkeys(feed for feed, _ in flat_candidates):
        entries = [e for feed, e in flat_candidates if feed == feed_url]
        batch = build_articles(category, feed_url, entries, cfg)
        if batch:
            per_feed_articles.append(batch)

    articles = interleave_batches(per_feed_articles)

    stats = {
        "feeds_total": len(sources),
        "feeds_ok": len(feed_results),
        "feeds_failed": failed,
        "feeds_skipped_disabled": skipped,
        "candidates": total_candidates,
        "saved": len(articles),
        "deferred_to_next_run": deferred,
        "shards": [],
        "upload_failed": [],
    }
    if not articles:
        LOG.info("  no new articles for %s", category)
        return stats

    touched = write_articles_to_shards(cfg.data_dir, category, articles, cfg)
    stats["shards"] = [p.name for p in touched]
    LOG.info(
        "  saved %d articles (candidates=%d, deferred=%d) -> %s",
        len(articles),
        total_candidates,
        deferred,
        ", ".join(stats["shards"]),
    )

    # Mark URLs as seen only after the data is safely written to disk.
    new_hashes = [url_hash(normalize_url(a["link"])) for a in articles]
    append_seen_urls(cfg.state_dir, new_hashes)
    seen.update(new_hashes)

    if not cfg.dry_run and cfg.upload:
        if uploader is None:
            uploader = HFUploader(cfg)
        to_upload = {p.name for p in touched} | set(pending.get(category, []))
        failed_names: list[str] = []
        for name in sorted(to_upload):
            path = cfg.data_dir / name
            if not path.exists():
                continue
            if not uploader.upload_file(category, path):
                failed_names.append(name)
        pending[category] = failed_names
        stats["upload_failed"] = failed_names
    return stats


def run(cfg: Config) -> int:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)

    seen = load_seen_urls(cfg.state_dir)
    health = load_feed_health(cfg.state_dir)
    pending = load_pending_uploads(cfg.state_dir)

    categories = list(cfg.categories) or list(CATEGORIES)
    uploader = HFUploader(cfg) if (cfg.upload and not cfg.dry_run and cfg.hf_token) else None
    if cfg.upload and not cfg.dry_run and not cfg.hf_token:
        LOG.error("HF_TOKEN is not set; data will be saved locally but NOT uploaded")

    started = utcnow()
    run_stats: dict[str, Any] = {"started_at": to_iso(started), "categories": {}}
    upload_failures = 0

    for category in categories:
        sources = NEWS_SOURCES.get(category, [])
        if not sources:
            LOG.warning("Unknown or empty category: %s", category)
            continue
        stats = process_category(category, sources, cfg, seen, health, pending, uploader)
        run_stats["categories"][category] = stats
        upload_failures += len(stats.get("upload_failed", []))

    run_stats["finished_at"] = to_iso(utcnow())
    run_stats["duration_seconds"] = round((utcnow() - started).total_seconds(), 1)
    run_stats["seen_urls_total"] = len(seen)

    save_json_atomic(cfg.state_dir / "feed_health.json", health)
    save_json_atomic(cfg.state_dir / "pending_uploads.json", pending)
    save_json_atomic(cfg.state_dir / "run_stats.json", run_stats)

    total_saved = sum(s["saved"] for s in run_stats["categories"].values())
    LOG.info(
        "PIPELINE COMPLETED in %.1fs: %d new articles across %d categories (seen=%d)",
        run_stats["duration_seconds"],
        total_saved,
        len(run_stats["categories"]),
        len(seen),
    )
    if upload_failures:
        LOG.error("%d shard uploads failed and were queued for retry", upload_failures)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="News dataset scraper")
    p.add_argument("--dry-run", action="store_true", help="Fetch + save locally, skip HF upload")
    p.add_argument("--no-upload", action="store_true", help="Alias for --dry-run (no HF upload)")
    p.add_argument("--no-extract", action="store_true", help="Skip full-article extraction (use RSS summaries)")
    p.add_argument("--category", action="append", default=[], help="Only process this category (repeatable)")
    p.add_argument("--limit-feeds", type=int, default=0, help="Only use the first N feeds per category (testing)")
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    args = build_parser().parse_args(argv)
    cfg = Config(
        dry_run=args.dry_run or args.no_upload,
        extract_content=not args.no_extract,
        categories=tuple(args.category),
    )
    if args.limit_feeds:
        for cat in (cfg.categories or tuple(CATEGORIES)):
            if cat in NEWS_SOURCES:
                NEWS_SOURCES[cat] = NEWS_SOURCES[cat][: args.limit_feeds]
    return run(cfg)


if __name__ == "__main__":
    sys.exit(main())
