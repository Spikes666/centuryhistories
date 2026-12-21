# 📜 Century Histories

A daily history flashcard game covering world history from pre-CE Middle East through the centuries, plus a daily nudge sent straight to your phone.

Content drawn from **Misquoting Jesus** (Bart Ehrman), **The Rest is History** (Tom Holland & Dominic Sandbrook), and **Dominion** (Tom Holland).

Live site: **https://centuries.nicksartino.com/** (custom domain, DNS on Cloudflare as a DNS-only CNAME to `spikes666.github.io`)

---

## What's here

- **The web app** — static HTML/JS, no build step. `game.html` is the daily multiple-choice quiz (10 questions: which century did it happen in?); `index.html` is a simple flashcard browser. The older Journey/Classic/Retro games are retired to `archive/`. Deployed automatically to GitHub Pages by `.github/workflows/deploy.yml`: pushes to `main` go live at the root, pushes to `dev` go live at `/dev/` as a preview.
- **The daily nudge** — `daily_flashcards_imessage.py` sends one fact per day via iMessage (macOS only, uses `osascript` + Messages.app) with a link to that day's quiz, scheduled with launchd. `send_sms.py` is an alternative that works anywhere (including a Raspberry Pi) via a Gmail-to-SMS gateway instead of iMessage. See below.
- **Content** — `flashcards/content.json` holds every century, fact, and thematic "thread." `update_content.py` calls the Claude API daily to generate new facts and pushes them straight to `main`.

## Running the daily iMessage script

This needs to run on a Mac (iMessage delivery is macOS-only). It picks a fact deterministically from today's date (same fact all day, a different one each morning) and sends it, with a link to that day's quiz, to the number in `~/.centuryhistories_phone` (or the `CENTURYHISTORIES_PHONE` env var), which stays out of the repo. No API keys or `.env` file needed — it reads directly from `flashcards/content.json`.

Run it by hand to check it; it prints a `--- PREVIEW ---` of the message before sending:

```bash
/usr/bin/python3 daily_flashcards_imessage.py
```

## Scheduling with launchd

Both daily jobs run as launchd agents rather than cron jobs: if the Mac is asleep at the scheduled time, launchd runs the job when it next wakes instead of skipping it.

| Job | Label | When | Python |
| --- | --- | --- | --- |
| Daily text | `com.centuryhistories.flashcards` | 8:00 | `/usr/bin/python3` (stdlib only) |
| New facts | `com.centuryhistories.update` | 7:44, 12:44, 18:44 | the repo's `.venv` (needs the `anthropic` SDK) |

The updater runs three times a day because a sleeping Mac often wakes for only a few seconds, sometimes before Wi-Fi is back. Once a day's update has succeeded, the later runs exit without doing anything.

Each job is a plist in `~/Library/LaunchAgents/`. launchd needs absolute paths, so replace `/Users/you/centuryhistories` with where your checkout lives. The daily text, `~/Library/LaunchAgents/com.centuryhistories.flashcards.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.centuryhistories.flashcards</string>
  <key>ProgramArguments</key>
  <array><string>/usr/bin/python3</string><string>/Users/you/centuryhistories/daily_flashcards_imessage.py</string></array>
  <key>WorkingDirectory</key><string>/Users/you/centuryhistories</string>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>8</integer><key>Minute</key><integer>0</integer></dict>
  <key>StandardOutPath</key><string>/tmp/flashcards.log</string>
  <key>StandardErrorPath</key><string>/tmp/flashcards.log</string>
</dict>
</plist>
```

The updater, `~/Library/LaunchAgents/com.centuryhistories.update.plist` (set up the venv first: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`, with Python 3.10+):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.centuryhistories.update</string>
  <key>ProgramArguments</key>
  <array><string>/Users/you/centuryhistories/.venv/bin/python</string><string>/Users/you/centuryhistories/update_content.py</string></array>
  <key>WorkingDirectory</key><string>/Users/you/centuryhistories</string>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Hour</key><integer>7</integer><key>Minute</key><integer>44</integer></dict>
    <dict><key>Hour</key><integer>12</integer><key>Minute</key><integer>44</integer></dict>
    <dict><key>Hour</key><integer>18</integer><key>Minute</key><integer>44</integer></dict>
  </array>
  <key>StandardOutPath</key><string>/dev/null</string>
  <key>StandardErrorPath</key><string>/Users/you/centuryhistories/update.err.log</string>
</dict>
</plist>
```

Load a job (and reload it after editing its plist):

```bash
launchctl bootout gui/$(id -u)/com.centuryhistories.update 2>/dev/null
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.centuryhistories.update.plist
```

Check on them, or run one right away:

```bash
launchctl list | grep centuryhistories               # second column: last exit code (0 = ok)
launchctl print gui/$(id -u)/com.centuryhistories.update
launchctl kickstart gui/$(id -u)/com.centuryhistories.flashcards
```

Logs: the daily text writes to `/tmp/flashcards.log`; the updater writes to `update.log` in the repo (errors from Python itself go to `update.err.log`). Both log files are git-ignored. If a run failed while the Mac was asleep, `pmset -g log | grep -E "Sleep|DarkWake"` shows when it was actually awake.

### Alternative: Gmail-to-SMS gateway

`send_sms.py` is a second delivery option that emails a fact through a carrier's email-to-SMS gateway (e.g. `vtext.com`) via Gmail SMTP instead of iMessage — useful if you want this running on a Raspberry Pi or anything that isn't a Mac. It keeps a shuffled "deck" in `sms_state.json` so every fact is seen once before any repeat. Requires a `~/.gmail_address` and `~/.gmail_app_password` file (a Gmail [app password](https://myaccount.google.com/apppasswords), not your real password).

## Updating content

`update_content.py` picks a random century, asks the Claude API for 5 new non-duplicate facts, geotags them, and commits + pushes the result to `flashcards/content.json` on `main`, whatever branch is checked out locally, so new facts go live right away. It reads the API key from `~/.anthropic_api_key` or `$ANTHROPIC_API_KEY`. It runs on the launchd schedule above, or by hand wherever you have git push access to this repo; `.venv/bin/python update_content.py --dry-run` generates and prints facts without writing or pushing anything. On a failure it texts an alert via iMessage (for network failures, only after 2 days without a successful update).

## Content coverage

Facts cycle sequentially through 23 centuries, from the pre-CE Middle East through the modern world. Facts within a century are also organized into cross-century "threads" (e.g. Medicine & Science) (used by the retired Journey game in `archive/`).
