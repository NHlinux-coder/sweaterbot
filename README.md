# SweaterBot 🎄

**The ugliest sweater on the internet, doing honest work.**

SweaterBot is a GitHub issue triage agent built for
[Fly.io Hack-mas 2026](https://fly.io/hackmas/) — entered for the
**Ugliest Sweater** category, quietly aiming at the Grand Prize too.
It lives on a Fly Sprite, reads open issues through the **Sprites
GitHub connector** (so no GitHub keys ever enter the Sprite), scores
every issue with a transparent deterministic rule set, sorts them onto
**Naughty / Nice lists**, and serves the report as the most gloriously
tacky Christmas sweater interface ever shipped: blinking lights, a
scrolling ticker, ornament score badges, an ASCII reindeer, and enough
dashed gold borders to make a designer weep into their eggnog.

Under the knitwear it is genuinely useful: every score shows its exact
points breakdown, the top 3 actions are computed from severity, age,
community heat, and missing labels, and frozen issues (>30 days
untouched) are flagged **FROZEN SOLID**.

## Why zero model cost

Hack-mas participants bring their own model subscription. SweaterBot
brings none: it is a deterministic rules agent in pure Python stdlib —
no LLM calls, no paid APIs, no dependencies to install. It fits inside
the $1 no-card Sprite credit, sleeps when idle, and wakes up knitting.

## Architecture

```
                ┌────────────────────────────────────────────┐
                │              Fly Sprite                    │
                │                                            │
  GitHub ──────▶│  Sprites GitHub connector (keys live here) │
                │            │                               │
                │            ▼                               │
                │  sweaterbot.py  (stdlib only, ~700 lines)  │
                │   ├─ fetch: connector → public API → demo  │
                │   ├─ classify: bug / wish / santa / raw    │
                │   ├─ score: severity+age+comments+labels   │
                │   └─ render: one-file tacky sweater HTML   │
                │            │                               │
                │   /, /run, /api/report, /health            │
                └────────────────────────────────────────────┘
```

Data sources, in priority order:

1. **Sprites GitHub connector** — set `CONNECTOR_URL` (gateway base URL
   from the connector docs after signup) and `REPO=owner/repo`.
   SweaterBot requests `{CONNECTOR_URL}/repos/{REPO}/issues?...`.
   *This is the one integration point to verify against the live
   connector docs after account signup; if the gateway path differs,
   only `_issues_url()` in `sweaterbot.py` changes.*
2. **Public GitHub API** — set only `REPO=owner/repo`. No token needed
   for public repos.
3. **Sample fixture** — built-in realistic demo issues, used with
   `--demo`, when no repo is configured, or as a labelled fallback if a
   live fetch fails (the page shows a warning banner instead of dying
   mid-demo).

## Scoring (fully transparent)

| Signal | Points |
| --- | --- |
| Severity keyword (`crash`, `data loss`, `security`, `urgent`, `broken`, `regression`) | +50 |
| Days since last update | +1/day, max +30 |
| Comments | +2 each, max +20 |
| No labels | +10 |

Categories: **NAUGHTY BUG**, **WISH LIST**, **DEAR SANTA** (questions),
**UNWRAPPED** (everything else). Naughty list = bugs + frozen issues.
Nice list = the rest. Every issue displays its breakdown, e.g.
`+50 severity · +6 age · +20 comments`.

## Run it

```sh
# Demo mode (sample fixture, zero setup)
python3 sweaterbot.py --demo --port 8080

# Live public repo, no token
REPO=owner/repo python3 sweaterbot.py

# On a Sprite with the GitHub connector
CONNECTOR_URL=https://<connector-gateway> REPO=owner/repo python3 sweaterbot.py

# One-shot JSON report (agent wake-up / cron style)
python3 sweaterbot.py --once --demo
```

Endpoints: `/` sweater report · `/run` force fresh triage
(`?format=json` for JSON) · `/api/report` full JSON report ·
`/health` liveness + source status. Reports are cached for
`CACHE_TTL_SECONDS` (default 300) so the Sprite can sleep between demos.

## Tests

```sh
python3 -m unittest -v   # 29 tests: classify, score caps, triage,
                         # XSS escaping, URL safety, connector
                         # preference, fallback, HTTP endpoints
```

## Security notes

- All issue titles, labels, and URLs are HTML-escaped; only
  `http(s)` issue links are rendered (`javascript:` etc. become `#`).
- No credentials are read, stored, or needed in demo/public mode. With
  the connector, GitHub auth stays in the connector — never on the Sprite.
- No external assets, fonts, or scripts. One file, one port.

## Hack-mas submission text

> SweaterBot is a gloriously tacky GitHub triage agent that lives on a
> Fly Sprite and reads open issues through the Sprites GitHub connector
> — no keys on the Sprite, no model bill. It scores every issue with
> fully transparent rules, sorts them onto Naughty/Nice lists, flags
> frozen issues, and serves the report as the ugliest Christmas sweater
> interface ever shipped. Deterministic Python stdlib, zero LLM cost,
> sleeps when idle.

## Demo script (45 seconds)

1. **0–8s** — Open the Sprite URL. Blinking lights, ticker, reindeer.
   "This is SweaterBot. It wears the ugliest sweater on the internet."
2. **8–20s** — Scroll to Santa's top 3 actions. "It triages real GitHub
   issues and tells me exactly what to fix first — security issue on
   top, score 76."
3. **20–32s** — Point at a score breakdown. "Every point is explained.
   No black box, no model bill — deterministic rules in stdlib Python."
4. **32–40s** — Show the Naughty/Nice lists and a FROZEN SOLID badge.
   "Bugs and frozen issues go on the Naughty list."
5. **40–45s** — Show `/health` or the source chip. "It runs on a Fly
   Sprite and reads issues through the GitHub connector, so no keys
   ever enter the Sprite. Naughty bugs first."

## Demo post draft (X / Bluesky / LinkedIn / Reddit)

> My Hack-mas agent wears the ugliest sweater on the internet and
> triages GitHub issues from inside a Fly Sprite via the GitHub
> connector. Naughty bugs first, every score explained, zero model
> bill. 🎄 @flydotio
>
> [demo video + Sprite URL]

## Remaining checklist before submit (deadline 2027-01-02 15:00 WIB)

- [ ] Create Fly.io account (no card — do not add one)
- [ ] Create Sprite, connect the GitHub connector
- [ ] Verify connector gateway URL/path against live docs; set
      `CONNECTOR_URL` + `REPO`; confirm source chip reads
      "Sprites GitHub connector"
- [ ] Push this repo public; point SweaterBot at a real repo with issues
- [ ] Record the 45-second demo; post it tagging @flydotio
- [ ] Submit code link + demo link + description before the deadline

## License

MIT — see `LICENSE`.
