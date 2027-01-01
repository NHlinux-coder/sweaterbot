#!/usr/bin/env python3
"""Tests for SweaterBot. Run: python3 -m unittest -v"""

import json
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

import sweaterbot as sb

NOW = datetime(2026, 12, 29, 16, 0, tzinfo=timezone.utc)


def make_issue(number=1, title="Something", labels=(), comments=0,
               age_days=0, body="", url=None):
    return {
        "number": number,
        "title": title,
        "body": body,
        "labels": [{"name": name} for name in labels],
        "comments": comments,
        "updated_at": (NOW - timedelta(days=age_days)).isoformat().replace("+00:00", "Z"),
        "html_url": url or f"https://github.com/example/repo/issues/{number}",
    }


class ClassifyTests(unittest.TestCase):
    def test_bug_by_label(self):
        self.assertEqual(sb.classify(make_issue(labels=["bug"])), sb.CATEGORY_BUG)

    def test_bug_by_title_keyword(self):
        self.assertEqual(sb.classify(make_issue(title="App crash on save")),
                         sb.CATEGORY_BUG)

    def test_feature(self):
        self.assertEqual(sb.classify(make_issue(labels=["enhancement"])),
                         sb.CATEGORY_FEATURE)
        self.assertEqual(sb.classify(make_issue(title="Feature request: dark mode")),
                         sb.CATEGORY_FEATURE)

    def test_question(self):
        self.assertEqual(sb.classify(make_issue(labels=["question"])),
                         sb.CATEGORY_QUESTION)
        self.assertEqual(sb.classify(make_issue(title="How do I export?")),
                         sb.CATEGORY_QUESTION)

    def test_unwrapped(self):
        self.assertEqual(sb.classify(make_issue(title="Docs typo", labels=["docs"])),
                         sb.CATEGORY_UNWRAPPED)

    def test_string_labels_tolerated(self):
        issue = make_issue()
        issue["labels"] = ["bug"]
        self.assertEqual(sb.classify(issue), sb.CATEGORY_BUG)


class ScoreTests(unittest.TestCase):
    def test_severity_keyword(self):
        result = sb.score_issue(make_issue(title="Crash on startup", labels=["bug"]), NOW)
        self.assertEqual(result["breakdown"]["severity"], 50)
        self.assertIn("crash", result["severity_hits"])

    def test_age_capped_at_30(self):
        result = sb.score_issue(make_issue(age_days=200, labels=["bug"]), NOW)
        self.assertEqual(result["breakdown"]["age"], 30)
        self.assertTrue(result["stale"])

    def test_comments_capped_at_20(self):
        result = sb.score_issue(make_issue(comments=99, labels=["bug"]), NOW)
        self.assertEqual(result["breakdown"]["comments"], 20)

    def test_unlabeled_bonus(self):
        self.assertEqual(sb.score_issue(make_issue(), NOW)["breakdown"]["unlabeled"], 10)
        self.assertEqual(
            sb.score_issue(make_issue(labels=["bug"]), NOW)["breakdown"]["unlabeled"], 0)

    def test_total_is_sum_of_breakdown(self):
        result = sb.score_issue(
            make_issue(title="Urgent crash", comments=5, age_days=10), NOW)
        self.assertEqual(result["total"], sum(result["breakdown"].values()))
        self.assertEqual(result["total"], 50 + 10 + 10 + 10)

    def test_missing_fields_do_not_crash(self):
        result = sb.score_issue({}, NOW)
        self.assertEqual(result["age_days"], 0)
        self.assertEqual(result["total"], 10)  # unlabeled only


class TriageTests(unittest.TestCase):
    def test_sorted_by_score_descending(self):
        issues = [
            make_issue(number=1, title="Typo", labels=["docs"], age_days=1),
            make_issue(number=2, title="Crash with data loss", labels=["bug"],
                       comments=20, age_days=40),
            make_issue(number=3, title="Add export", labels=["enhancement"], age_days=5),
        ]
        report = sb.triage(issues, now=NOW)
        self.assertEqual([i["number"] for i in report["issues"]], [2, 3, 1])

    def test_naughty_nice_split(self):
        issues = [
            make_issue(number=1, title="Crash", labels=["bug"]),
            make_issue(number=2, title="Old docs", labels=["docs"], age_days=90),
            make_issue(number=3, title="Add export", labels=["enhancement"]),
        ]
        report = sb.triage(issues, now=NOW)
        self.assertEqual({i["number"] for i in report["naughty"]}, {1, 2})
        self.assertEqual({i["number"] for i in report["nice"]}, {3})
        self.assertEqual(report["stats"]["frozen"], 1)

    def test_top_actions_capped_at_three_and_mention_top_issue(self):
        report = sb.triage(sb.sample_issues(NOW), now=NOW)
        self.assertLessEqual(len(report["top_actions"]), 3)
        # Security issue #121 outranks the crash #128: 50 severity + 6 age
        # + 20 comments = 76 vs 50 + 2 + 20 = 72.
        self.assertIn("#121", report["top_actions"][0])

    def test_empty_input(self):
        report = sb.triage([], now=NOW)
        self.assertEqual(report["stats"]["open_issues"], 0)
        self.assertEqual(report["top_actions"], [])

    def test_fixture_is_realistic_and_sorted(self):
        report = sb.triage(sb.sample_issues(NOW), now=NOW)
        self.assertEqual(report["stats"]["open_issues"], 12)
        scores = [i["score"] for i in report["issues"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertGreater(report["stats"]["bugs"], 0)
        self.assertGreater(report["stats"]["frozen"], 0)


class SafetyTests(unittest.TestCase):
    def test_xss_title_is_escaped(self):
        evil = make_issue(number=666,
                          title='<script>alert("xss")</script>',
                          labels=["bug"],
                          url='https://github.com/example/repo/issues/666')
        report = sb.triage([evil], now=NOW)
        page = sb.render_html(report, "test", None)
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;", page)

    def test_javascript_url_neutralised(self):
        self.assertEqual(sb.safe_url("javascript:alert(1)"), "#")
        self.assertEqual(sb.safe_url("data:text/html;base64,AAAA"), "#")
        self.assertEqual(sb.safe_url("https://github.com/a/b"),
                         "https://github.com/a/b")

    def test_ampersand_escaped_once(self):
        report = sb.triage(sb.sample_issues(NOW), now=NOW)
        page = sb.render_html(report, "test", None)
        self.assertIn("reminders &amp; snooze", page)
        self.assertNotIn("&amp;amp;", page)


class FetchTests(unittest.TestCase):
    def setUp(self):
        self._saved = (sb.CONNECTOR_URL, sb.REPO, sb.DEMO_MODE)
        sb._cache.update(report=None, source=None, warning=None, fetched_at=0.0)

    def tearDown(self):
        sb.CONNECTOR_URL, sb.REPO, sb.DEMO_MODE = self._saved
        sb._cache.update(report=None, source=None, warning=None, fetched_at=0.0)

    def test_demo_mode_uses_fixture(self):
        sb.DEMO_MODE = True
        issues, source, warning = sb.fetch_issues()
        self.assertEqual(len(issues), 12)
        self.assertIn("demo", source)
        self.assertIsNone(warning)

    def test_connector_preferred_over_public_api(self):
        sb.DEMO_MODE = False
        sb.CONNECTOR_URL = "https://connector.example"
        sb.REPO = "owner/repo"
        seen = []

        def fake_fetch(url):
            seen.append(url)
            return [make_issue(number=7, title="Crash", labels=["bug"])]

        original = sb._fetch_json
        sb._fetch_json = fake_fetch
        try:
            issues, source, _ = sb.fetch_issues()
        finally:
            sb._fetch_json = original
        self.assertEqual(len(issues), 1)
        self.assertIn("connector", source)
        self.assertTrue(seen[0].startswith("https://connector.example/repos/owner/repo/"))

    def test_pull_requests_filtered_out(self):
        sb.DEMO_MODE = False
        sb.CONNECTOR_URL = ""
        sb.REPO = "owner/repo"
        original = sb._fetch_json
        sb._fetch_json = lambda url: [
            make_issue(number=1, title="Crash", labels=["bug"]),
            {**make_issue(number=2, title="PR"), "pull_request": {"url": "x"}},
        ]
        try:
            issues, source, _ = sb.fetch_issues()
        finally:
            sb._fetch_json = original
        self.assertEqual([i["number"] for i in issues], [1])
        self.assertIn("public GitHub API", source)

    def test_live_failure_falls_back_with_warning(self):
        sb.DEMO_MODE = False
        sb.CONNECTOR_URL = ""
        sb.REPO = "owner/repo"
        original = sb._fetch_json

        def boom(url):
            raise OSError("network is knitting")

        sb._fetch_json = boom
        try:
            issues, source, warning = sb.fetch_issues()
        finally:
            sb._fetch_json = original
        self.assertEqual(len(issues), 12)
        self.assertIn("failed", source)
        self.assertIn("sample fixture", warning)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved_demo = sb.DEMO_MODE
        sb.DEMO_MODE = True
        sb._cache.update(report=None, source=None, warning=None, fetched_at=0.0)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), sb.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        sb.DEMO_MODE = cls._saved_demo

    def get(self, path):
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}{path}", timeout=10) as response:
            return response.status, response.headers.get_content_type(), \
                response.read().decode()

    def test_health(self):
        status, ctype, body = self.get("/health")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "application/json")
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["model_cost_usd"], 0)

    def test_homepage_renders_sweater(self):
        status, ctype, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "text/html")
        self.assertIn("SWEATERBOT", body)
        self.assertIn("Naughty list", body)
        self.assertIn("Nice list", body)
        self.assertIn("top 3 actions", body)

    def test_api_report_json(self):
        status, _ctype, body = self.get("/api/report")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["stats"]["open_issues"], 12)
        self.assertEqual(len(payload["top_actions"]), 3)

    def test_run_json(self):
        status, _ctype, body = self.get("/run?format=json")
        self.assertEqual(status, 200)
        self.assertIn("generated_at", json.loads(body))

    def test_404(self):
        try:
            self.get("/chimney")
            self.fail("expected HTTPError")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 404)


if __name__ == "__main__":
    unittest.main()
