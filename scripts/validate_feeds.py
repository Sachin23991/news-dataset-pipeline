#!/usr/bin/env python3
"""Validate every RSS feed in scripts/feeds.py.

Usage:
    python scripts/validate_feeds.py [--json report.json] [--category tech]
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import requests  # noqa: E402
import feedparser  # noqa: E402

from feeds import NEWS_SOURCES  # noqa: E402
from scraper import USER_AGENT  # noqa: E402


def check(url: str, timeout: float = 12.0) -> dict:
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/xml, text/xml, */*"},
        )
        feed = feedparser.parse(resp.content)
        entries = len(feed.entries or [])
        return {
            "url": url,
            "ok": resp.status_code < 400 and entries > 0,
            "status": resp.status_code,
            "entries": entries,
        }
    except Exception as exc:  # noqa: BLE001
        return {"url": url, "ok": False, "status": None, "entries": 0, "error": str(exc)[:150]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", dest="json_out", default="")
    parser.add_argument("--category", action="append", default=[])
    parser.add_argument("--workers", type=int, default=16)
    args = parser.parse_args()

    cats = args.category or list(NEWS_SOURCES)
    urls = [(c, u) for c in cats for u in NEWS_SOURCES.get(c, [])]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(lambda item: (item[0], check(item[1])), urls))

    by_cat: dict[str, dict[str, int]] = {}
    for cat, res in results:
        stats = by_cat.setdefault(cat, {"ok": 0, "total": 0})
        stats["total"] += 1
        stats["ok"] += int(res["ok"])

    for cat, stats in by_cat.items():
        print(f"{cat}: {stats['ok']}/{stats['total']} feeds working")
    bad = [(c, r) for c, r in results if not r["ok"]]
    for cat, r in bad:
        print(f"  DEAD [{cat}] {r['url']} ({r.get('status')} {r.get('error', '')})")

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps([{"category": c, **r} for c, r in results], indent=2), encoding="utf-8"
        )
    return 0 if all(r["ok"] for _, r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
