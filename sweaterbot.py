#!/usr/bin/env python3
"""SweaterBot — the tackiest GitHub triage agent alive.

Built for Fly.io Hack-mas 2026 (Ugliest Sweater category, and quietly
aiming at the Grand Prize too). SweaterBot lives on a Fly Sprite, reads
open GitHub issues through the Sprites GitHub connector (so no GitHub
keys ever enter the Sprite), scores every issue with a transparent,
deterministic rule set, sorts them onto Naughty / Nice lists, and
serves the report as the ugliest Christmas sweater interface ever
shipped.

Design choices that matter for the contest:
  * Zero model cost. No LLM calls, no paid APIs, stdlib only. The whole
    agent fits in the $1 no-card Sprite credit and sleeps when idle.
  * Three data sources, in priority order:
      1. Sprites GitHub connector  (CONNECTOR_URL env, set after signup)
      2. Public GitHub API          (REPO=owner/repo, no token needed)
      3. Built-in sample fixture    (demo mode, works before signup)
    If a live fetch fails, SweaterBot falls back to the sample fixture
    and says so in a banner instead of dying mid-demo.
  * Every score is explainable: the report shows the exact points each
    issue earned and why. No black box, just knitwear.

Endpoints:
  GET /            the sweater report (cached, ?refresh=1 to re-run)
  GET /run         force a fresh triage run (HTML, or ?format=json)
  GET /api/report  the full triage report as JSON
  GET /health      liveness + data-source status as JSON

CLI:
  python3 sweaterbot.py --demo            serve the sample fixture
  python3 sweaterbot.py --repo owner/repo serve live public-API triage
  python3 sweaterbot.py --once --demo     print one JSON report, exit
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --------------------------------------------------------------------------
# Configuration (environment first, CLI flags override in main())
# --------------------------------------------------------------------------

CONNECTOR_URL = os.environ.get("CONNECTOR_URL", "").rstrip("/")
REPO = os.environ.get("REPO", "").strip()
GITHUB_API_URL = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
DEMO_MODE = os.environ.get("DEMO_MODE", "").lower() in ("1", "true", "yes")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))
CACHE_TTL_SECONDS = int(os.environ.get("CACHE_TTL_SECONDS", "300"))
FETCH_TIMEOUT_SECONDS = 20

SEVERITY_KEYWORDS = ("crash", "data loss", "security", "urgent", "broken", "regression")
STALE_DAYS = 30

CATEGORY_BUG = "NAUGHTY BUG"
CATEGORY_FEATURE = "WISH LIST"
CATEGORY_QUESTION = "DEAR SANTA"
CATEGORY_UNWRAPPED = "UNWRAPPED"


# --------------------------------------------------------------------------
# Sample fixture — realistic issues so the demo works before the
# connector exists. Dates are relative to "now" so ages stay believable.
# --------------------------------------------------------------------------

def sample_issues(now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)

    def ago(days: float) -> str:
        return (now - timedelta(days=days)).isoformat().replace("+00:00", "Z")

    raw = [
        (128, "App crashes on startup after the 2.4 update", ["bug", "priority: high"], 34, 2,
         "Since updating, the app crashes before the main window appears. "
         "Happens on every launch, data loss if I had unsaved work open."),
        (121, "Security: session token still valid after password change", ["bug", "security"], 21, 6,
         "Changing the password does not revoke existing sessions. "
         "This feels urgent for anyone sharing a device."),
        (117, "Export to CSV produces empty file for large projects", ["bug"], 12, 11,
         "Exports over roughly 5,000 rows come out as a 0-byte file. "
         "Smaller projects export fine."),
        (112, "Add keyboard shortcut for quick search", ["enhancement"], 9, 18,
         "Ctrl+K style quick search would speed up daily navigation a lot."),
        (108, "How do I migrate a workspace from the old format?", ["question"], 4, 3,
         "Is there a migration tool, or do I re-import everything by hand?"),
        (104, "Dark mode contrast on settings page is hard to read", ["bug", "ui"], 7, 24,
         "Grey text on dark grey background in settings. "
         "WCAG contrast ratio looks well under 4.5:1."),
        (99, "Feature request: recurring reminders & snooze", ["feature request"], 15, 31,
         "Weekly recurring reminders with a snooze option, please. "
         "The & in this title also proves our HTML escaping works."),
        (95, "Sync silently stops after laptop wakes from sleep", [], 6, 42,
         "After waking from sleep, sync shows a green tick but nothing "
         "actually uploads until the app is restarted."),
        (91, "Docs example for webhooks returns 404", ["documentation"], 2, 47,
         "The webhook example in the docs points at a URL that 404s."),
        (88, "Support arm64 Linux builds", ["enhancement"], 26, 63,
         "Raspberry Pi and other arm64 boards cannot run the current build."),
        (84, "Typo in onboarding email subject line", ["documentation", "good first issue"], 1, 5,
         "Subject says 'Welcom' instead of 'Welcome'."),
        (79, "Intermittent error when uploading attachments over 10 MB", ["bug"], 11, 88,
         "Uploads over 10 MB fail about half the time with a generic error. "
         "Retrying usually works, which makes it hard to reproduce."),
    ]
    issues = []
    for number, title, labels, comments, age_days, body in raw:
        issues.append({
            "number": number,
            "title": title,
            "body": body,
            "labels": [{"name": name} for name in labels],
            "comments": comments,
            "updated_at": ago(age_days),
            "created_at": ago(age_days + 4),
            "html_url": f"https://github.com/example/sweaterbot-demo/issues/{number}",
            "user": {"login": "demo-maintainer"},
        })
    return issues


# --------------------------------------------------------------------------
# Fetching issues: connector -> public API -> fixture
# --------------------------------------------------------------------------

def _fetch_json(url: str) -> object:
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "SweaterBot/1.0 (Fly Hack-mas)",
    })
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
        return json.load(response)


def _issues_url(base: str, repo: str) -> str:
    query = urllib.parse.urlencode({"state": "open", "per_page": 100, "sort": "updated"})
    return f"{base}/repos/{repo}/issues?{query}"


def fetch_issues() -> tuple[list[dict], str, str | None]:
    """Return (issues, source_label, warning_or_None).

    Never raises: a failed live fetch falls back to the sample fixture
    with a visible warning, so a demo never dies on stage.
    """
    if DEMO_MODE:
        return sample_issues(), "sample fixture (demo mode)", None

    attempts: list[tuple[str, str]] = []
    if CONNECTOR_URL and REPO:
        attempts.append((_issues_url(CONNECTOR_URL, REPO),
                         "Sprites GitHub connector"))
    if REPO:
        attempts.append((_issues_url(GITHUB_API_URL, REPO),
                         "public GitHub API"))

    errors: list[str] = []
    for url, label in attempts:
        try:
            data = _fetch_json(url)
            if not isinstance(data, list):
                raise ValueError(f"expected a list of issues, got {type(data).__name__}")
            issues = [i for i in data if isinstance(i, dict) and "pull_request" not in i]
            return issues, label, None
        except Exception as exc:  # noqa: BLE001 - demo must not die
            errors.append(f"{label}: {exc}")

    if attempts:
        warning = ("Live fetch failed (" + "; ".join(errors) +
                   "). Showing the sample fixture instead — no issues were harmed.")
        return sample_issues(), "sample fixture (live fetch failed)", warning

    return sample_issues(), "sample fixture (no repo configured)", None


# --------------------------------------------------------------------------
# Triage rules — deterministic, transparent, zero model cost
# --------------------------------------------------------------------------

def _label_names(issue: dict) -> list[str]:
    names = []
    for label in issue.get("labels") or []:
        if isinstance(label, dict) and label.get("name"):
            names.append(str(label["name"]))
        elif isinstance(label, str):
            names.append(label)
    return names


def classify(issue: dict) -> str:
    labels = " ".join(_label_names(issue)).lower()
    title = str(issue.get("title") or "").lower()
    haystack = f"{labels} {title}"
    if any(k in haystack for k in ("bug", "crash", "error", "broken", "regression")):
        return CATEGORY_BUG
    if any(k in haystack for k in ("feature", "enhancement", "request")):
        return CATEGORY_FEATURE
    if "question" in labels or title.strip().endswith("?"):
        return CATEGORY_QUESTION
    return CATEGORY_UNWRAPPED


def parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def score_issue(issue: dict, now: datetime) -> dict:
    """Score one issue; return total plus the full points breakdown."""
    title = str(issue.get("title") or "")
    body = str(issue.get("body") or "")
    text = f"{title} {body}".lower()
    labels = _label_names(issue)
    comments = int(issue.get("comments") or 0)
    updated = parse_time(issue.get("updated_at")) or now
    age_days = max(0, (now - updated).days)

    severity_hits = [k for k in SEVERITY_KEYWORDS if k in text]
    breakdown = {
        "severity": 50 if severity_hits else 0,
        "age": min(age_days, 30),
        "comments": min(comments * 2, 20),
        "unlabeled": 10 if not labels else 0,
    }
    return {
        "total": sum(breakdown.values()),
        "breakdown": breakdown,
        "severity_hits": severity_hits,
        "age_days": age_days,
        "stale": age_days > STALE_DAYS,
        "labels": labels,
        "comments": comments,
    }


def safe_url(value: object) -> str:
    url = str(value or "")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return url
    return "#"


def triage(issues: list[dict], now: datetime | None = None) -> dict:
    """Run the full triage: score, sort, split Naughty/Nice, top actions."""
    now = now or datetime.now(timezone.utc)
    scored = []
    for issue in issues:
        result = score_issue(issue, now)
        category = classify(issue)
        scored.append({
            "number": issue.get("number"),
            "title": str(issue.get("title") or "(untitled issue)"),
            "url": safe_url(issue.get("html_url")),
            "category": category,
            "score": result["total"],
            "breakdown": result["breakdown"],
            "severity_hits": result["severity_hits"],
            "age_days": result["age_days"],
            "stale": result["stale"],
            "labels": result["labels"],
            "comments": result["comments"],
        })
    scored.sort(key=lambda i: (-i["score"], i["number"] or 0))

    naughty = [i for i in scored if i["category"] == CATEGORY_BUG or i["stale"]]
    naughty_ids = {id(i) for i in naughty}
    nice = [i for i in scored if id(i) not in naughty_ids]

    stats = {
        "open_issues": len(scored),
        "naughty": len(naughty),
        "nice": len(nice),
        "frozen": sum(1 for i in scored if i["stale"]),
        "unlabeled": sum(1 for i in scored if not i["labels"]),
        "bugs": sum(1 for i in scored if i["category"] == CATEGORY_BUG),
        "oldest_days": max((i["age_days"] for i in scored), default=0),
        "average_score": round(sum(i["score"] for i in scored) / len(scored), 1) if scored else 0,
    }

    actions: list[str] = []
    for issue in scored[:3]:
        reasons = []
        if issue["severity_hits"]:
            reasons.append("severity keyword: " + ", ".join(issue["severity_hits"][:2]))
        if issue["stale"]:
            reasons.append(f"frozen for {issue['age_days']} days")
        elif issue["age_days"] >= 14:
            reasons.append(f"waiting {issue['age_days']} days")
        if issue["comments"] >= 10:
            reasons.append(f"{issue['comments']} comments of community heat")
        if not issue["labels"]:
            reasons.append("still unlabeled")
        reason_text = "; ".join(reasons) if reasons else "highest remaining priority score"
        actions.append(
            f"#{issue['number']} \"{issue['title']}\" — score {issue['score']} ({reason_text})."
        )
    if stats["unlabeled"] and len(actions) < 3:
        actions.append(f"Label the {stats['unlabeled']} unlabeled issue(s) so nothing "
                       "stays UNWRAPPED under the tree.")
    if stats["frozen"] and len(actions) < 3:
        actions.append(f"Thaw or close the {stats['frozen']} frozen issue(s) untouched "
                       f"for over {STALE_DAYS} days.")

    return {
        "generated_at": now.strftime("%Y-%m-%d %H:%M UTC"),
        "repo": REPO or "example/sweaterbot-demo",
        "stats": stats,
        "top_actions": actions[:3],
        "naughty": naughty,
        "nice": nice,
        "issues": scored,
    }


# --------------------------------------------------------------------------
# Report cache — the Sprite sleeps between demos, so cache aggressively
# --------------------------------------------------------------------------

_cache_lock = threading.Lock()
_cache: dict = {"report": None, "source": None, "warning": None, "fetched_at": 0.0}


def get_report(force: bool = False) -> tuple[dict, str, str | None]:
    with _cache_lock:
        fresh = (time.time() - _cache["fetched_at"]) < CACHE_TTL_SECONDS
        if _cache["report"] is not None and fresh and not force:
            return _cache["report"], _cache["source"], _cache["warning"]
        issues, source, warning = fetch_issues()
        report = triage(issues)
        report["source"] = source
        report["warning"] = warning
        _cache.update(report=report, source=source, warning=warning,
                      fetched_at=time.time())
        print(f"[sweaterbot] triage run: {report['stats']['open_issues']} issues "
              f"from {source}", flush=True)
        return report, source, warning


# --------------------------------------------------------------------------
# The sweater itself — intentionally tacky, still readable, no assets
# --------------------------------------------------------------------------

REINDEER = r"""
      \_/
   -- (o o) --
      \_/
   __/   \__
  /  SWEATER \
 |   BOT     |
  \_________/
     | | | |
""".strip("\n")

CSS = """
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{
  margin:0;color:#1d2b1f;
  font-family:Verdana,Geneva,Tahoma,sans-serif;
  background:
    repeating-linear-gradient(45deg,rgba(255,255,255,.06) 0 14px,transparent 14px 28px),
    repeating-linear-gradient(-45deg,rgba(0,0,0,.08) 0 14px,transparent 14px 28px),
    repeating-linear-gradient(0deg,#8f0016 0 90px,#b3001b 90px 180px,#045c31 180px 270px,#046a38 270px 360px);
  min-height:100vh;
}
.lights{display:flex;justify-content:space-between;padding:10px 14px 0;max-width:1180px;margin:auto}
.lights span{width:14px;height:14px;border-radius:50%;border:2px solid #123524;
  animation:twinkle 1.6s infinite alternate}
.lights span:nth-child(4n+1){background:#ffe600}.lights span:nth-child(4n+2){background:#ff4d6d}
.lights span:nth-child(4n+3){background:#4dd0ff}.lights span:nth-child(4n){background:#7dff6a}
.lights span:nth-child(odd){animation-delay:.4s}.lights span:nth-child(3n){animation-delay:.8s}
@keyframes twinkle{from{opacity:.35;transform:scale(.82)}to{opacity:1;transform:scale(1.12)}}
.wrap{max-width:1180px;margin:auto;padding:14px 16px 44px}
header{
  background:#fff;border:6px dashed #f4c542;outline:4px solid #046a38;
  border-radius:18px;padding:22px 24px;display:grid;
  grid-template-columns:1fr auto;gap:18px;align-items:center;
  box-shadow:0 10px 0 rgba(0,0,0,.25);
}
h1{
  margin:0;font-family:"Comic Sans MS","Chalkboard SE","Segoe Print",cursive;
  font-size:clamp(1.9rem,6vw,3.6rem);line-height:1.05;color:#b3001b;
  text-shadow:2px 2px 0 #f4c542,4px 4px 0 #046a38;letter-spacing:.5px;
}
.tagline{margin:10px 0 0;font-size:1.02rem;line-height:1.55;max-width:42rem}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}
.chip{background:#046a38;color:#fff;border:2px dotted #ffe600;border-radius:999px;
  padding:5px 12px;font-size:.82rem;font-weight:bold}
.chip.red{background:#b3001b}
.reindeer{margin:0;font-family:"Courier New",monospace;font-weight:bold;color:#046a38;
  font-size:.82rem;line-height:1.25;background:#fdf6d8;border:3px dotted #b3001b;
  border-radius:12px;padding:12px 14px;white-space:pre;width:fit-content}
.ticker{overflow:hidden;background:#123524;color:#ffe600;border:3px solid #f4c542;
  border-radius:10px;margin-top:16px;font-weight:bold}
.ticker div{display:inline-block;white-space:nowrap;padding:8px 0;
  animation:scroll 26s linear infinite}
@keyframes scroll{from{transform:translateX(0)}to{transform:translateX(-50%)}}
.warning{background:#fff3cd;border:4px dashed #b3001b;border-radius:12px;
  padding:12px 16px;margin-top:16px;font-weight:bold;line-height:1.5}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-top:16px}
.stat{background:#fff;border:4px solid #123524;border-radius:14px;padding:14px;
  text-align:center;box-shadow:0 6px 0 rgba(0,0,0,.25)}
.stat b{display:block;font-size:1.9rem;color:#b3001b;
  font-family:"Comic Sans MS","Chalkboard SE",cursive}
.stat span{font-size:.8rem;font-weight:bold;text-transform:uppercase;letter-spacing:.06em}
.actions{background:#123524;color:#fff;border:6px dashed #ffe600;border-radius:18px;
  padding:20px 24px;margin-top:16px;box-shadow:0 10px 0 rgba(0,0,0,.25)}
.actions h2,.list h2{margin:0 0 12px;
  font-family:"Comic Sans MS","Chalkboard SE","Segoe Print",cursive}
.actions h2{color:#ffe600;font-size:1.7rem}
.actions ol{margin:0;padding-left:1.4rem;line-height:1.65}
.actions li{margin:6px 0}
.lists{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:16px;align-items:start}
.list{background:#fff;border-radius:18px;padding:20px;box-shadow:0 10px 0 rgba(0,0,0,.25)}
.list.naughty{border:6px solid #b3001b;outline:3px dashed #f4c542}
.list.nice{border:6px solid #046a38;outline:3px dashed #f4c542}
.list h2{font-size:1.55rem}
.list.naughty h2{color:#b3001b}.list.nice h2{color:#046a38}
.issue{display:grid;grid-template-columns:56px 1fr;gap:12px;padding:13px 0;
  border-top:3px dotted #c9b458}
.issue:first-of-type{border-top:none}
.ornament{width:52px;height:52px;border-radius:50%;display:grid;place-items:center;
  color:#fff;font-weight:bold;font-size:1.05rem;border:3px dashed #ffe600;
  background:radial-gradient(circle at 32% 28%,#ff8fa3,#b3001b 62%)}
.nice .ornament{background:radial-gradient(circle at 32% 28%,#8fe3ae,#046a38 62%)}
.issue h3{margin:0 0 5px;font-size:1rem;line-height:1.4}
.issue h3 a{color:#123524;text-decoration-color:#f4c542;text-decoration-thickness:3px}
.issue h3 a:hover{color:#b3001b}
.meta{font-size:.82rem;line-height:1.55;color:#43534a}
.pill{display:inline-block;border-radius:999px;padding:2px 9px;font-size:.72rem;
  font-weight:bold;color:#fff;background:#6b5b00;vertical-align:1px}
.pill.bug{background:#b3001b}.pill.feature{background:#046a38}
.pill.question{background:#1756a9}.pill.unwrapped{background:#6b5b00}
.pill.frozen{background:#4dd0ff;color:#123524}
.label{display:inline-block;background:#fdf6d8;border:1.5px solid #c9b458;
  border-radius:6px;padding:0 6px;font-size:.74rem;margin-right:4px}
.breakdown{font-family:"Courier New",monospace;font-size:.78rem;color:#5a4a00}
.empty{line-height:1.6}
footer{background:#fff;border:4px dotted #046a38;border-radius:14px;
  padding:16px 20px;margin-top:16px;line-height:1.65;font-size:.92rem}
footer code{background:#fdf6d8;padding:1px 6px;border-radius:5px}
.run{display:inline-block;background:#b3001b;color:#fff;font-weight:bold;
  border:3px dashed #ffe600;border-radius:999px;padding:9px 18px;
  text-decoration:none;margin-top:14px}
.run:hover{background:#046a38}
@media (max-width:860px){
  header{grid-template-columns:1fr;padding:18px}
  h1{font-size:2.05rem;text-shadow:2px 2px 0 #f4c542}
  .reindeer{justify-self:start}
  .stats{grid-template-columns:repeat(2,1fr)}
  .lists{grid-template-columns:1fr}
  .lights span:nth-child(even){display:none}
}
@media (prefers-reduced-motion:reduce){
  .lights span,.ticker div{animation:none}
  html{scroll-behavior:auto}
}
"""

PILL_CLASS = {
    CATEGORY_BUG: "bug",
    CATEGORY_FEATURE: "feature",
    CATEGORY_QUESTION: "question",
    CATEGORY_UNWRAPPED: "unwrapped",
}


def _issue_html(issue: dict) -> str:
    esc = html.escape
    breakdown = issue["breakdown"]
    parts = []
    if breakdown["severity"]:
        parts.append(f"+{breakdown['severity']} severity")
    if breakdown["age"]:
        parts.append(f"+{breakdown['age']} age")
    if breakdown["comments"]:
        parts.append(f"+{breakdown['comments']} comments")
    if breakdown["unlabeled"]:
        parts.append(f"+{breakdown['unlabeled']} unlabeled")
    breakdown_text = " · ".join(parts) if parts else "no points — suspiciously perfect"
    labels = "".join(f'<span class="label">{esc(label)}</span>' for label in issue["labels"])
    frozen = ' <span class="pill frozen">FROZEN SOLID</span>' if issue["stale"] else ""
    return f"""
      <article class="issue">
        <div class="ornament" title="Priority score">{issue['score']}</div>
        <div>
          <h3><a href="{esc(issue['url'], quote=True)}">#{esc(str(issue['number']))}
            {esc(issue['title'])}</a></h3>
          <div class="meta">
            <span class="pill {PILL_CLASS[issue['category']]}">{esc(issue['category'])}</span>{frozen}
            &nbsp;{issue['age_days']}d since update ·
            {issue['comments']} comment{'' if issue['comments'] == 1 else 's'}
            {labels}
          </div>
          <div class="breakdown">{esc(breakdown_text)}</div>
        </div>
      </article>"""


def render_html(report: dict, source: str, warning: str | None) -> str:
    esc = html.escape
    stats = report["stats"]
    ticker_text = (
        "★ NAUGHTY BUGS FIRST ★ NO KEYS ON THE SPRITE ★ ZERO MODEL BILL ★ "
        "SCORES EXPLAINED, NOT GUESSED ★ FROZEN ISSUES THAWED WEEKLY ★ "
    )
    actions = "".join(f"<li>{esc(action)}</li>" for action in report["top_actions"])
    if not actions:
        actions = "<li>Nothing open. Santa is suspicious. Go enjoy some cocoa.</li>"
    naughty = "".join(_issue_html(i) for i in report["naughty"]) or \
        '<p class="empty">No naughty issues. Either the codebase is perfect ' \
        'or nobody filed anything. Check again after the holidays.</p>'
    nice = "".join(_issue_html(i) for i in report["nice"]) or \
        '<p class="empty">The Nice list is empty. Every issue is naughty, ' \
        'frozen, or both. Bold strategy.</p>'
    warning_html = f'<div class="warning">{esc(warning)}</div>' if warning else ""
    lights = "".join("<span></span>" for _ in range(24))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SweaterBot — Naughty/Nice GitHub Triage</title>
<meta name="description" content="A gloriously tacky GitHub triage agent living on a Fly Sprite.">
<style>{CSS}</style>
</head>
<body>
<div class="lights" aria-hidden="true">{lights}</div>
<div class="wrap">
  <header>
    <div>
      <h1>SWEATERBOT</h1>
      <p class="tagline">The ugliest sweater on the internet, doing honest work:
      triaging GitHub issues from inside a Fly Sprite through the Sprites
      GitHub connector. No keys on the Sprite. No model bill. Naughty bugs first.</p>
      <div class="chips">
        <span class="chip">repo: {esc(report['repo'])}</span>
        <span class="chip red">source: {esc(source)}</span>
        <span class="chip">knitted at {esc(report['generated_at'])}</span>
      </div>
      <a class="run" href="/run">Run triage again</a>
    </div>
    <pre class="reindeer" aria-label="ASCII reindeer wearing a sweater">{esc(REINDEER)}</pre>
  </header>

  <div class="ticker" aria-hidden="true"><div>{esc(ticker_text * 2)}</div></div>
  {warning_html}

  <section class="stats" aria-label="Triage summary">
    <div class="stat"><b>{stats['open_issues']}</b><span>open issues</span></div>
    <div class="stat"><b>{stats['naughty']}</b><span>naughty list</span></div>
    <div class="stat"><b>{stats['frozen']}</b><span>frozen &gt; {STALE_DAYS} days</span></div>
    <div class="stat"><b>{stats['average_score']}</b><span>average score</span></div>
  </section>

  <section class="actions">
    <h2>★ Santa's top 3 actions ★</h2>
    <ol>{actions}</ol>
  </section>

  <main class="lists">
    <section class="list naughty">
      <h2>Naughty list ({stats['naughty']})</h2>
      {naughty}
    </section>
    <section class="list nice">
      <h2>Nice list ({stats['nice']})</h2>
      {nice}
    </section>
  </main>

  <footer>
    <strong>How the score is knitted:</strong>
    +50 for a severity keyword (crash, data loss, security, urgent, broken,
    regression), +1 per day since last update (max +30), +2 per comment
    (max +20), +10 if the issue has no labels. Deterministic rules, zero
    LLM calls — every point is shown next to its issue.
    Data arrives via the Sprites GitHub connector (<code>CONNECTOR_URL</code>),
    the public GitHub API (<code>REPO=owner/repo</code>), or the built-in
    sample fixture for demos. Machine-readable report:
    <code>/api/report</code> · health: <code>/health</code>.
  </footer>
</div>
</body>
</html>"""


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "SweaterBot/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"[sweaterbot] {self.address_string()} {fmt % args}", flush=True)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload, indent=2).encode(),
                   "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        path = parsed.path.rstrip("/") or "/"

        if path == "/health":
            self._send_json(200, {
                "status": "ok",
                "service": "sweaterbot",
                "repo": REPO or None,
                "connector_configured": bool(CONNECTOR_URL),
                "demo_mode": DEMO_MODE,
                "model_cost_usd": 0,
            })
            return

        if path == "/api/report":
            report, _source, _warning = get_report(force=query.get("refresh") == ["1"])
            self._send_json(200, report)
            return

        if path == "/run":
            report, source, warning = get_report(force=True)
            if query.get("format") == ["json"] or \
                    "application/json" in self.headers.get("Accept", ""):
                self._send_json(200, report)
            else:
                self._send(200, render_html(report, source, warning).encode(),
                           "text/html; charset=utf-8")
            return

        if path == "/":
            report, source, warning = get_report(force=query.get("refresh") == ["1"])
            self._send(200, render_html(report, source, warning).encode(),
                       "text/html; charset=utf-8")
            return

        self._send_json(404, {"error": "not found",
                              "hint": "try /, /run, /api/report, /health"})


def main(argv: list[str] | None = None) -> int:
    global CONNECTOR_URL, REPO, DEMO_MODE, HOST, PORT
    parser = argparse.ArgumentParser(description="SweaterBot — tacky GitHub triage agent")
    parser.add_argument("--demo", action="store_true",
                        help="serve the built-in sample fixture")
    parser.add_argument("--repo", default=None, help="owner/repo to triage")
    parser.add_argument("--connector-url", default=None,
                        help="Sprites GitHub connector gateway base URL")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--once", action="store_true",
                        help="run one triage, print the JSON report, exit")
    args = parser.parse_args(argv)

    if args.demo:
        DEMO_MODE = True
    if args.repo:
        REPO = args.repo
    if args.connector_url:
        CONNECTOR_URL = args.connector_url.rstrip("/")
    if args.host:
        HOST = args.host
    if args.port:
        PORT = args.port

    if args.once:
        report, _source, _warning = get_report(force=True)
        print(json.dumps(report, indent=2))
        return 0

    server = ThreadingHTTPServer((HOST, PORT), Handler)
    mode = "demo fixture" if DEMO_MODE else (REPO or "sample fixture")
    print(f"[sweaterbot] serving on http://{HOST}:{PORT} ({mode})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[sweaterbot] hanging up the sweater. Bye.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
