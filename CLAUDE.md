# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A daily-history-facts project with two halves:

1. **A static web app** (plain HTML/CSS/JS, no build step, no `package.json`) deployed to GitHub Pages via `.github/workflows/deploy.yml`. Pushes to `main` deploy to the site root at **https://centuries.nicksartino.com/** (set by the workflow's `cname:`; the DNS record lives in Cloudflare and must stay DNS-only, not proxied, or GitHub can't renew its HTTPS certificate); pushes to `dev` deploy to `/dev/` (a preview copy, `keep_files: true` so the two don't clobber each other).
2. **Python delivery/content scripts** that text one fact a day, with a link to that day's quiz, to the phone number in `~/.centuryhistories_phone` or `$CENTURYHISTORIES_PHONE` (kept out of the repo, which is public) (macOS iMessage, or a Gmail-to-SMS gateway as an alternative that doesn't require a Mac) and a script that uses the Claude API to generate new facts daily.

There is no test suite, linter, or build tooling in this repo — verification is manual (open the HTML in a browser, or run a Python script and read its printed preview/log output).

## Content data model

`flashcards/content.json` is the single source of truth for all facts and is fetched by `index.html` **directly from GitHub raw** (`https://raw.githubusercontent.com/Spikes666/centuryhistories/main/flashcards/content.json`), not from a local relative path — so a local edit to this file has no visible effect in a browser until it's pushed to `main`.

Shape:
```
{
  "centuries": [
    { "id", "label", "summary", "era", "facts": [
        { "fact", "map_label", "map_url", "map_iframe" }
    ]}
  ],
  "threads": [
    { "id", "name", "icon", "description", "waypoints": [
        { "century_id", "fact_index", "connective" }
    ]}
  ]
}
```
- `centuries` are ordered chronologically; `facts` within a century are also delivery-ordered (scripts rely on list order, not dates in the text).
- `era` groups centuries into six buckets used for styling/icons (Ancient World, Medieval, Renaissance & Reformation, Age of Exploration & Enlightenment, Industrial Age, Modern World) — see `ERA_ICONS`/`ERA_STYLES` blocks duplicated in each HTML file and in `daily_flashcards_imessage.py`/`send_sms.py`.
- `map_iframe`/`map_url` are OpenStreetMap embed/static-map URLs keyed off a lat/lng. New facts from `update_content.py` get their place and coordinates from the model itself; older facts were geotagged by keyword. The keyword→coordinate lookup table (`REGIONS`, now only a fallback in the updater) exists **in triplicate**: `update_content.py`'s `get_region()`, `remap_content.py`, and `remap_content_v2.py`. If you add a new region keyword, keep these in sync (`remap_content_v2.py` is the most refined/latest version; `remap_content.py` is the older one that's still checked in for reference).
- `threads` define "Subject Thread Journey" paths through history (e.g. Medicine & Science) — an ordered list of waypoints, each pointing at a `century_id` + `fact_index` in `centuries`, connected by narrative `connective` sentences. Only `flashcards/content.json` has `threads` (used only by the archived Journey game); the root-level `content.json` does not (see below).
- There is a second, much smaller `content.json` at the repo root (6 centuries, no `threads`) — it is not fetched by any frontend or script and looks like a stale/earlier snapshot. Don't confuse it with `flashcards/content.json`.

## Frontend apps

Standalone, single-file HTML documents, each with inline `<style>` and `<script>` — no shared JS module, no bundler. Logic (fact parsing, scoring, localStorage helpers) is duplicated across files rather than factored out; when fixing a bug in one, check whether the same bug exists in the others.

- **`index.html`** — simple flashcard browser: "today's facts" view plus a "browse by era/century" view. Fetches content async in `loadContent()`.
- **`game.html`** — the daily multiple-choice quiz (the only live game since 2026-12-18). Ten questions a day, seeded from the date so everyone gets the same set; ~70% "When did this happen?" (a fact with its years/century phrases masked by `maskDates()`, pick from 4 nearby centuries) and ~30% "Which of these happened in the Nth century?" (4 masked first sentences). `?f=<century_id>.<fact_index>` makes that fact question 1 — the daily iMessage links this way so the quiz opens on that morning's card. After the daily round you can play unlimited random practice rounds. State (in-progress round, per-day history for streaks) lives in `localStorage` under `ch_quiz_v1`. Content is fetched from the relative `flashcards/content.json` first (so `/dev/` uses dev's facts), falling back to GitHub raw main.
- **`game-classic.html`, `retro-game.html`** — redirect stubs to `game.html`, so old bookmarks keep working.
- **`archive/`** — the retired games (the Journey + Classic `game.html`, `game-classic.html`, `retro-game.html`: Jeopardy/Wordle/Chrono minigames and the C64-styled retro UI), kept for reference. Excluded from the Pages deploy via `exclude_assets`; to bring one back, move it out of `archive/`. Note `keep_files: true` means old files already on `gh-pages` stay until removed there by hand.

The GitHub Pages deploy is dumb static hosting: whatever HTML/JS is committed is what ships, so changes are live as soon as they land on `main` (or `dev` for the `/dev/` preview) and the Pages workflow runs.

## Python scripts

All scripts resolve `flashcards/content.json` relative to their own file location (`os.path.dirname(os.path.abspath(__file__))`), so they work regardless of the caller's cwd — unlike the frontends, they read the **local** file, not the GitHub raw copy.

- **`daily_flashcards_imessage.py`** — the primary delivery script. macOS-only (needs Messages.app + `osascript`), sends 1 fact/day, using the date as a random seed so the fact is stable within a day but differs day-to-day (no state file). Runs daily at 8:00 via the launchd agent `com.centuryhistories.flashcards` with `/usr/bin/python3` (stdlib only), logging to `/tmp/flashcards.log` (see Scheduling below); a Raspberry Pi can't run this one since it has no Messages.app. The message ends with a link to `game.html?f=<century_id>.<fact_index>`, so the quiz opens on the fact just sent.
- **`send_sms.py`** — alternative delivery (also linking to `game.html`) via a Gmail-to-SMS-gateway (`vtext.com`) instead of iMessage, for running on something other than a Mac (e.g. a Raspberry Pi). 1 fact/day, using a persisted shuffled "deck" (`sms_state.json`) so all facts are seen once before any repeat, reshuffling when exhausted. Reads Gmail credentials from `~/.gmail_address` / `~/.gmail_app_password` — not env vars. `sms_state.json` is gitignored — don't expect it to exist in a fresh checkout.
- **`update_content.py`** — daily content generator (launchd agent `com.centuryhistories.update`, runs with the repo's `.venv` Python). Picks one of the 5 thinnest centuries, sends every existing fact for it to Claude via the official `anthropic` SDK (model from `$CENTURY_MODEL`, default `claude-sonnet-5-5`; effort from `$CENTURY_EFFORT`, default `medium`; server-side refusal fallback on), and gets back 5 new facts as structured JSON with a place label, lat/lng and zoom per fact. It builds the map fields from those coordinates (keyword `get_region()` only as a fallback), and **commits + pushes the new facts straight to `main`** (the live site), whatever branch the local checkout is on: it reads `content.json` from `origin/main`, builds the commit on top of it with git plumbing (a throwaway index, so the working tree and current branch are untouched), and pushes. It then updates the local branch: a fast-forward (and push, keeping `/dev/` current) when the branch has nothing of its own, otherwise a local-only merge so unmerged `dev` work never ships. Runs at 7:44, 12:44 and 18:44; once that day's update has succeeded (it checks `update.log`), later runs exit silently. Because launchd often fires it during a seconds-long maintenance wake of a sleeping Mac, it holds the Mac awake with `caffeinate` while running, waits up to 10 min for DNS, and uses a 120 s API timeout with retries. This script has side effects on git history when run for real; use `--dry-run` to generate and print without writing or pushing. Logs to `update.log` in the repo; Python-level errors go to `update.err.log` (both git-ignored). On a failure it texts an iMessage alert via `daily_flashcards_imessage.send_imessage`: right away for a retired model, bad key, rejected push and the like, but for network failures only after 2 days without a successful update.
- **`fetch_content.py`** — a one-off migration script that rewrote `index.html` to fetch content remotely instead of inlining it; not part of the regular workflow, kept as a record of that change.
- **`remap_content.py`** / **`remap_content_v2.py`** — one-off batch scripts that re-derive `map_label`/`map_iframe` for every fact in `flashcards/content.json` from a keyword table. Not run automatically; run manually when the geotagging table is improved. v2 has tighter/less-false-positive-prone keyword matching than v1.

## Working in this repo

- Only `update_content.py` has a dependency (`anthropic`, in `requirements.txt`). Set it up with `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt` (needs Python 3.10+; macOS's `/usr/bin/python3` is 3.9, so the venv was built from anaconda's 3.11). The other scripts are stdlib-only.
- To "run" a frontend change, just open the HTML file in a browser (or serve the directory) — there's no dev server or build.
- Running `daily_flashcards_imessage.py` **sends a real text**: it prints a `--- PREVIEW ---` first, then delivers. To see the message without sending, import it instead: `CENTURYHISTORIES_PHONE=+10000000000 python3 -c "import daily_flashcards_imessage as d; print(d.format_message(d.get_todays_fact(d.load_content())))"`. For the updater, use `--dry-run`.

## Scheduling (launchd)

Both daily jobs are launchd agents (not cron, so a run missed while the Mac sleeps fires on wake). The README's "Scheduling with launchd" section has the full plists and is the user-facing version of this.

| Job | Label (`~/Library/LaunchAgents/<label>.plist`) | When | Python | Logs |
| --- | --- | --- | --- | --- |
| Daily text | `com.centuryhistories.flashcards` | 8:00 | `/usr/bin/python3` | `/tmp/flashcards.log` |
| New facts | `com.centuryhistories.update` | 7:44, 12:44, 18:44 | repo `.venv/bin/python` | `update.log`, `update.err.log` |

- Status: `launchctl list | grep centuryhistories` (second column is the last exit code) or `launchctl print gui/$(id -u)/<label>`.
- After editing a plist, reload it: `launchctl bootout gui/$(id -u)/<label>` then `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist`. Run one now with `launchctl kickstart gui/$(id -u)/<label>` (for the flashcards job that sends a real text).
- When a run fails, check the log for the actual error before blaming launchd. Network errors (DNS failure, a request that hung for minutes) usually mean the Mac was asleep: `pmset -g log | grep -E "Sleep|DarkWake"` shows when it was actually awake.
- When editing the fact/century/thread data model, update `flashcards/content.json` (not the root `content.json`), and remember every consumer re-derives its own flattened fact list from `centuries` — there's no shared parsing helper between the frontends and the Python scripts.
