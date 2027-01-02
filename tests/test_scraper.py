"""Unit tests for the news dataset scraper.

Run with:  python -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import scraper  # noqa: E402


def make_entry(link="https://example.com/a?utm_source=x", title="Test title", summary="<p>Hello &amp; welcome</p>"):
    return {
        "title": title,
        "link": link,
        "summary": summary,
        "content_encoded": "",
        "published": "2027-01-01T00:00:00+00:00",
    }


class TestUtilities(unittest.TestCase):
    def test_normalize_url_strips_tracking_and_slash(self):
        self.assertEqual(
            scraper.normalize_url("HTTPS://Example.com:443/news/story/?utm_source=x&fbclid=1&id=7#frag"),
            "https://example.com/news/story?id=7",
        )

    def test_normalize_url_keeps_meaningful_query(self):
        self.assertEqual(
            scraper.normalize_url("https://example.com/rss?category=Markets"),
            "https://example.com/rss?category=Markets",
        )

    def test_clean_html(self):
        self.assertEqual(
            scraper.clean_html("<p>Hello &amp; <b>world</b></p><script>x()</script>"),
            "Hello & world",
        )
        self.assertEqual(scraper.clean_text("  a\n\t b  "), "a b")

    def test_parse_published_from_struct_time(self):
        entry = {"published_parsed": (2027, 1, 2, 3, 4, 5, 0, 0, 0)}
        self.assertEqual(scraper.parse_published(entry), "2027-01-02T03:04:05+00:00")

    def test_parse_published_from_string(self):
        entry = {"published": "Fri, 01 Jan 2027 12:30:00 GMT"}
        self.assertEqual(scraper.parse_published(entry), "2027-01-01T12:30:00+00:00")


class TestState(unittest.TestCase):
    def test_seen_urls_migration_and_append(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "seen_urls.json").write_text(json.dumps(["aaa", "bbb"]), encoding="utf-8")
            seen = scraper.load_seen_urls(state)
            self.assertEqual(seen, {"aaa", "bbb"})
            self.assertTrue((state / "seen_urls.txt").exists())
            self.assertFalse((state / "seen_urls.json").exists())

            scraper.append_seen_urls(state, ["ccc"])
            seen2 = scraper.load_seen_urls(state)
            self.assertEqual(seen2, {"aaa", "bbb", "ccc"})

    def test_feed_health_legacy_and_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "feed_health.json").write_text(json.dumps({"http://old": 3}), encoding="utf-8")
            health = scraper.load_feed_health(state)
            self.assertEqual(health["http://old"]["failures"], 3)

            cfg = scraper.Config(max_feed_failures=3, feed_cooldown_hours=6)
            now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
            url = "https://bad.example/feed"
            for _ in range(2):
                scraper.record_feed_failure(health, url, "HTTP 500", cfg, now)
            self.assertFalse(scraper.is_feed_disabled(health, url, now))
            scraper.record_feed_failure(health, url, "HTTP 500", cfg, now)
            self.assertTrue(scraper.is_feed_disabled(health, url, now))
            self.assertFalse(scraper.is_feed_disabled(health, url, now + timedelta(hours=7)))

            scraper.record_feed_success(health, url, now)
            self.assertEqual(health[url]["failures"], 0)
            self.assertFalse(scraper.is_feed_disabled(health, url, now))


class TestSharding(unittest.TestCase):
    def test_rotation_creates_new_shards_without_losing_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            cfg = scraper.Config(max_file_size_bytes=400)
            articles = [
                {"title": f"Article {i}", "content": "x" * 120, "link": f"https://e.com/{i}"}
                for i in range(10)
            ]
            touched = scraper.write_articles_to_shards(data_dir, "tech", articles, cfg)
            self.assertGreater(len(touched), 1)
            self.assertEqual(touched[0].name, "tech_001.jsonl")
            self.assertEqual(touched[1].name, "tech_002.jsonl")

            total = 0
            for path in sorted(data_dir.glob("tech_*.jsonl")):
                lines = path.read_text(encoding="utf-8").splitlines()
                total += len(lines)
                for line in lines:
                    json.loads(line)
            self.assertEqual(total, 10)

    def test_legacy_file_is_shard_one_and_rolls_to_002(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            legacy = data_dir / "tech.jsonl"
            legacy.write_text("x" * 500 + "\n", encoding="utf-8")
            cfg = scraper.Config(max_file_size_bytes=400)
            touched = scraper.write_articles_to_shards(
                data_dir, "tech", [{"title": "New", "content": "y" * 50}], cfg
            )
            self.assertEqual([p.name for p in touched], ["tech_002.jsonl"])
            self.assertEqual(legacy.read_text(encoding="utf-8"), "x" * 500 + "\n")

    def test_shards_are_ordered_numerically(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            for name in ["tech.jsonl", "tech_002.jsonl", "tech_010.jsonl"]:
                (data_dir / name).write_text("", encoding="utf-8")
            shards = scraper.list_category_shards(data_dir, "tech")
            self.assertEqual([n for n, _ in shards], [1, 2, 10])
            self.assertEqual(shards[-1][1].name, "tech_010.jsonl")


class TestProcessing(unittest.TestCase):
    def test_interleave_fairness(self):
        batches = [[{"id": 1}, {"id": 2}, {"id": 3}], [{"id": 4}]]
        merged = scraper.interleave_batches(batches)
        self.assertEqual([x["id"] for x in merged], [1, 4, 2, 3])

    def test_process_candidates_dedup_and_summary_fallback(self):
        cfg = scraper.Config(extract_content=False, allowed_languages=("en",), min_content_chars=10)
        entries = [
            make_entry(link="https://example.com/a?utm_source=feed", title="Hello world news"),
            make_entry(link="https://example.com/a", title="Duplicate via normalized URL"),
            make_entry(link="https://example.com/b", title="Another story", summary="Short summary text for story b"),
        ]
        seen = set()
        seen_run = set()
        articles = scraper.process_candidates("tech", "https://feed.example/rss", entries, seen, seen_run, cfg)
        self.assertEqual(len(articles), 2)
        self.assertEqual(articles[0]["content_source"], "rss_summary")
        self.assertEqual(articles[0]["content"], "Hello & welcome")
        self.assertEqual(articles[0]["language"], "en")

    def test_process_candidates_skips_seen(self):
        cfg = scraper.Config(extract_content=False, allowed_languages=(), min_content_chars=5)
        entry = make_entry(link="https://example.com/x", title="Seen story")
        seen = {scraper.url_hash("https://example.com/x")}
        articles = scraper.process_candidates(
            "tech", "https://feed.example/rss", [entry], seen, set(), cfg
        )
        self.assertEqual(articles, [])

    def test_fetch_feed_parses_rss(self):
        rss = b"""<?xml version="1.0"?>
        <rss version="2.0"><channel><title>T</title>
        <item><title>Item One</title><link>https://example.com/1</link>
        <description>Desc one</description><pubDate>Fri, 01 Jan 2027 10:00:00 GMT</pubDate></item>
        </channel></rss>"""
        cfg = scraper.Config()
        fake_resp = mock.Mock(status_code=200, content=rss)
        with mock.patch.object(scraper.requests, "get", return_value=fake_resp):
            entries = scraper.fetch_feed("https://feed.example/rss", cfg)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["title"], "Item One")
        self.assertEqual(entries[0]["link"], "https://example.com/1")
        self.assertEqual(entries[0]["published"], "2027-01-01T10:00:00+00:00")

    def test_fetch_feed_raises_on_http_error(self):
        cfg = scraper.Config()
        fake_resp = mock.Mock(status_code=404, content=b"")
        with mock.patch.object(scraper.requests, "get", return_value=fake_resp):
            with self.assertRaises(RuntimeError):
                scraper.fetch_feed("https://feed.example/rss", cfg)


if __name__ == "__main__":
    unittest.main()
