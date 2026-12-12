# ticket-buzz

Poll ticket sources, push to your phone, let Air Relay buzz your Fitbit Air.

```
band's site / social  ->  ntfy push  ->  Android notification  ->  Air Relay  ->  wrist
     (this script)                        (ntfy app)              (BLE haptics)
```

## Why it works this way

The Fitbit Air has **no vibration API** and **mirrors no phone notifications**. Its motor
fires for alarms and health alerts only. Every working "notifications on the Air" app does
the same trick: it speaks the band's own BLE protocol (`Gattlink -> DTLS 1.2 -> CoAP /settings`)
and flips the **haptic strength** setting, which makes the motor pulse. There is no other path.

So the real question was never the wrist — it was the missing first hop. A cloud agent that
polls a ticket page every 15 minutes is late before the buzz matters; a local poller at
60-120 s is an order of magnitude better. That is what this script is.

## Quick start

```bash
# 1. Copy the example and set your own topic. The topic name is effectively a password.
cp config.example.json config.json     # then edit topic + source URLs

# 2. Prove the publish + read-back hops before touching the phone.
python ticket_buzz.py diag --config config.json

# 3. Send one real push and check the wrist.
python ticket_buzz.py test-notify --config config.json

# 4. Dry run: shows what it would push, changes no state.
python ticket_buzz.py run --once --dry-run --config config.json

# 5. Run it.
python ticket_buzz.py run --config config.json          # loop on each source's interval
python ticket_buzz.py run --once --config config.json   # one pass (Task Scheduler)
```

Tests: `python3 -m unittest discover -v` (poller, manual webhook test, and Phase 1 webhook delivery; no live network access needed).

## Config

| Key | Meaning |
| --- | --- |
| `ntfy.server` | `https://ntfy.sh` or your self-hosted server. Use `https` — `http://` is only for local testing, since any credentials below would then travel in clear text |
| `ntfy.topic` | Topic name. **Anyone who knows it can read and publish** on the public server — make it long and random |
| `ntfy.priority` | `high` or `urgent`. `min`/`low` are **rejected at config time** (see below) |
| `ntfy.tags` | ntfy tags/emoji, e.g. `["ticket"]` |
| `ntfy.token` / `username`+`password` | Optional, only for an auth-enabled self-hosted server |
| `state_file` | Where seen-item keys are remembered (`state/seen.json`) |
| `sources[].name` | Shown in the notification title |
| `sources[].url` | Page to fetch |
| `sources[].interval_seconds` | Loop mode: how often to re-check this source |
| `sources[].extract.type` | `regex` (one item per match) or `hash` (notify on any page change) |
| `sources[].extract.pattern` | Regex. Put your signal words here: `tickets\|on sale\|presale` |
| `official_hosts` | Optional allowlist of bare domains. A link on one of these — or on a subdomain, so `ticketmundo.com.ve` covers `rawayana.ticketmundo.com.ve` — wins the tap target; every other link in the same match is named in the body on a `NOT OFFICIAL` line. Entries must be bare, valid domains: a full URL, a port, a path, a dotless entry like `com`, or a malformed hostname like `ra_wayana.com` or `rawayana..com` is a config error. Unset means pass the first link through, exactly as before. See *Official links vs resale* below |
| `grok_webhook.enabled` | Optional boolean switch for Phase 1 automatic Grok webhook delivery (default `false`; overridden by `TICKET_BUZZ_GROK_WEBHOOK_ENABLED`). URL and key are **never** allowed in config — they come from `GROK_WEBHOOK_URL` / `GROK_WEBHOOK_KEY` env secrets |
| `grok_webhook.timeout_seconds` | Optional HTTP timeout in seconds for Grok webhook POSTs (`1`–`30`, default `15`) |
| `sources[].grok_webhook` | Optional per-source webhook relevance policy: `"always"` (dedicated Rawayana ticket source), `"rawayana"` (default — only when the matched snippet or trusted URL mentions `rawayana`), or `"never"` (never triggers Grok) |

**Prefer `regex` over `hash`.** `hash` fires on *any* byte change — timestamps, ad rotation,
A/B markup — so it is noisy on real sites. Use it only for a page with no stable anchor.

**Make every match actionable.** The shipped `config.gh.json` matches the band's inline tour
rows (`['ca','2026-12-12','Caracas, VE',…,'https://…']`) and its reveal timer
(`const REVEAL_AT = '…'`), not bare keywords: every match must carry a date or a link, because
the match text is what gets hashed and what the notification shows. A fragment like
`REVEAL_AT);` can never change, so keying on it watches nothing and alerts with nothing to
open. `test_ticket_buzz.py` fails if a shipped pattern ever emits a match with neither.
`rawayana.com/tour` is deliberately **not** a separate source: it serves the byte-identical
body as the homepage, so it would only re-watch the same bytes.

## The silent-notification trap (the reason for the priority guard)

Air Relay's rule, straight from its own listing: *notifications your phone keeps silent stay
silent on your Air.* ntfy maps `min` and `low` priority to silent notifications, which means
a low-priority push is delivered, seen by the phone, and **never reaches your wrist**.

This script refuses to start with `min`/`low` rather than let you debug an invisible wrist.

## The manual part (cannot be automated for you)

Four taps, once, on the phone:

1. **Pair the Air in Google Health first.** Air Relay borrows the pairing; it cannot create one.
2. Install **Air Relay** ("Fitbit Air Notifier") from Google Play. Installing from the Play
   Store rather than an APK also avoids Android's *restricted setting* block, which otherwise
   blocks notification access for sideloaded apps.
3. Grant **notification access** and **Nearby devices**.
4. In Air Relay: enable the **ntfy** app, give it a distinctive pattern (e.g. two pulses,
   `high` strength), and add a keyword rule for `ticket`. Air Relay supports up to 20 rules x
   20 keywords, whole-word and case-insensitive, so one rule per source name works well.
   Optionally allow background use without restrictions if its Home screen suggests it —
   otherwise Android may pause it once the screen has been off a while.

**In the ntfy Android app, turn instant delivery on *for this subscription*.** It is not a
Settings toggle any more: open the topic list, **long-press the subscription → Settings**, and
toggle **Instant delivery**. The app then holds its own connection instead of waiting for
Firebase, and you get a permanent **"Subscription Service"** notification in the shade — that
notification *is* the proof it engaged; no notification means you are still on FCM.

Why this matters concretely: the app uses Firebase only for `ntfy.sh`, and Firebase routinely
delivers minutes to hours late, or not until you open the app. Observed here: pushes published
at 15:28 and 15:33 sat unread on the server until the topic was opened, then arrived in ~1 s
once instant delivery was on — with the screen locked and the app swiped out of recents.

Then, in the same subscription settings:

- **Keep alerting for highest priority → ON.** It reads "max priority notifications only alert
  once" while off, so a single buzz is all you get for an alert you may not feel.
- **Alert when disconnected → alert me.** The default ("never notify") makes a dead connection
  silent by design, which is the failure mode this whole file exists to avoid.

Give **Air Relay** the same treatment as ntfy: battery **Unrestricted** plus notification
access. It is the app that posts to the band, so Android pausing *it* silences the wrist even
while the phone is buzzing.

The phone needs some data connection (WiFi or mobile) — instant delivery rides a websocket over
whatever is up, and reconnects within seconds when the network changes.

**Do Not Disturb:** ntfy's channel can be set to override DND, but only if you enable that
per channel. Otherwise DND can swallow the alert before Air Relay ever sees it.

## Honest latency budget

| Hop | Cost |
| --- | --- |
| Your poll interval | 60-120 s (vs ~15 min for a cloud agent's web-page watcher) |
| ntfy publish -> phone | ~1 s with instant delivery, unbounded with FCM |
| Phone notification -> Air Relay -> wrist | a few seconds (BLE handshake) |

Total: your interval dominates. **This is not a sniping tool** — the phone notification is what
you act on; the wrist is the pocket/silent-mode backup. Air Relay also does not replay missed
alerts: if the phone is asleep and the band is busy, that buzz is gone.

## Limits to design around

- ntfy.sh: **250 messages/day**, 4 KB per message, roughly 60 burst requests. A 120 s poll that
  matches nothing sends nothing, so this is only reached by a noisy `regex` or `hash` source.
- This protocol is reverse-engineered and version-sensitive: a firmware or app update can break
  the buzz with no warning. Keep the phone notification as the primary channel.

## Exit codes

`0` ok, `1` a source or publish failed (item kept for retry), `2` invalid config.

A publish failure deliberately does **not** mark the item as seen, so the next run retries it
instead of silently losing the ticket.

## Your sources: who watches what

Two watchers, one wrist. Splitting it this way avoids double alerts and plays to each side's
strength:

| Source | Watcher | Path to your wrist |
| --- | --- | --- |
| `rawayana.com` (incl. reveal timers in the page code), the Seated tour API, `dondeeselafter.com/rawayana-tour`, Ticketmundo landing links on the homepage **and** the conciertos tab (+ a `hash` fallback there), `58-nation.com` | This poller, every 10 minutes via the Cloudflare dispatcher | ntfy push -> Air Relay "ntfy app" rule |
| X `@Rawayana`, Instagram `@rawayana`, Instagram `@58nation` | Grok (the socials no cloud runner can reach logged in) | Grok alert -> Cloudflare grok-relay Worker -> Telegram bot -> Air Relay "Telegram" keyword rule (Android Grok push never arrives; see `cloudflare/grok-relay/README.md`) |

The two watchers overlap on purpose: Grok also reads `58-nation.com` and Ticketmundo, because an
announcement is judged from posts, not from page bytes. Dedupe is per watcher, so an
announcement can buzz twice — see *The Grok routine* below.

### Source health (verified 2026-12-11)

Silence is only meaningful if you know which sources *can* speak. Everything below was
checked against the live pages, not assumed:

| Source | Can it fire today? | What fires it | Evidence |
| --- | --- | --- | --- |
| `rawayana.com` | yes | the reveal timer moves, or a Caracas tour row appears (match carries the row's ticket URL) | one live match today, already seen; pattern pinned by tests |
| `seated api caracas` | yes | a tour event whose date and address both say Caracas | API reachable, event shape verified, 0 Caracas events today |
| `dondeeselafter.com/rawayana-tour` | sentinel | the page's `data-artist-id` changes, which means the Seated URL above is stale | page is a 4.7 KB widget shell with the *same* tour id: no dates live there |
| `ticketmundo.com.ve` | yes | a new `https://<slug>.ticketmundo.com.ve/` landing link on the homepage or the conciertos tab (`regex`), or the `rawayana.ticketmundo.com.ve` candidate landing going live (name `regex` canary) | every event is its own subdomain (Los Mesoneros appears **only** as its homepage href — its display name is not in the bytes at all); De La Rose proved landings can exist unlinked from every page, which the canary covers for the band's plain-name slug; `failures=1` naming `ticketmundo rawayana landing` is the expected steady state until that DNS exists |
| `58-nation.com` | no | nothing: the page is a 1.5 KB placeholder | kept as a cheap canary, not as coverage |

Two consequences worth remembering. A `0 matches` run from the last two rows is **expected**
and is not evidence that the poller is broken. And a source that matches a *constant* string
is worse than no source: the match can never change, so it can never buzz — that is why
`rawayana.com/tour` was dropped (identical body to the homepage) and why the tour page above
watches its tour id instead of its static labels.

Ticketmundo needs three sources because its listings disagree with each other. Los Mesoneros
(a concert) is linked from the **homepage** but not the conciertos tab; Morat is on the
conciertos tab; and **De La Rose** (`delarose.ticketmundo.com.ve`, a live event) is linked
from no server-rendered page at all — not the homepage, not the tab, not the sitemap (static
pages only), and the site search renders client-side. So each watched page is keyed on landing
links (`https://<slug>.ticketmundo.com.ve/`), not names: display names are mostly absent from
the bytes, and the match is itself the link to open. A new landing link on either page buzzes
once. **No `hash` source works anywhere on Ticketmundo**: every page embeds a server-render
clock (`\"$D2026-12-11T16:18:11.484Z\"`), so whole-body bytes churn on each rebuild (observed
rebuilds ~12 minutes apart) and a hash would buzz on the clock, not on events. The De La Rose
gap is half-closed by a **canary**: `ticketmundo rawayana landing` watches
`https://rawayana.ticketmundo.com.ve/` directly, keyed on the band's name — guaranteed on the
band's own landing, and a new match (an \"on sale\" line appearing) re-buzzes on the day it
matters. Ticketmundo has no wildcard DNS, so that subdomain simply does not resolve today:
the canary fails as a *named, expected* failure every run, and the day Ticketmundo creates
the landing it serves the name and buzzes — possibly before any listing links it. Consequences
for log health: steady state is `failures=1` naming `ticketmundo rawayana landing`; anything
else in `failures` is a real problem. Caveat: plain artist-name slugs are the common case
(`delarose`, `losmesoneros`, `carlosjelambi`) but not guaranteed (`moratenvenezuela`,
`lasso2027`), so the Grok social path still matters, and on announcement day try the variant
subdomains manually. The first run after deploying a new Ticketmundo source buzzes once to
record the current page as the baseline — treat that buzz as the end-to-end proof, or tick
`seed` on one manual run to swallow it.

X and Instagram are deliberately **not** in `config.gh.json`: a cloud runner polling them hits
login walls and bot blocks, so that path would fail silently. Grok already watches them logged-in.

### Official links vs resale (why `official_hosts` exists)

The alert's tap target used to be the first `http(s)` link in the matched text, whatever host it
belonged to. That is fine until a page carries a resale or affiliate banner *above* the official
link: the buzz then looks identical and opens the wrong site on the one day it matters.

`official_hosts` fixes the ordering and the labelling, and deliberately **never suppresses the
alert** — a silent miss on the day tickets drop is the failure this whole script exists to
prevent:

- a link on an allowlisted host wins the tap, even when an unlisted one appears before it;
- every unlisted link is named in the body on a `NOT OFFICIAL` line, so you see what the page
  tried to sell you — the line lists the links themselves, never a bare "this link";
- that line says what a tap does: *the tap opens the official link above*, or *the tap opens the
  watched page, not this link* when the match holds no official link at all;
- with no allowlisted link at all, the tap falls back to the watched page;
- matching is dot-anchored: `ticketmundo.com.ve` allows `rawayana.ticketmundo.com.ve` but never
  `ticketmundo.com.ve.example.net`, so a lookalike domain cannot pass itself off as official;
- prose punctuation after a link is trimmed before the host is read: `entradas en
  https://rawayana.ticketmundo.com.ve/,` is still the official link, and the tap opens the bare
  URL without the comma. A path or query keeps every character it needs;
- a malformed entry is a config error (exit 2), not a silent no-op — a full URL, a port, a path,
  a dotless entry like `com` or a bad label like `ra_wayana.com` or `rawayana..com` would
  otherwise mark every genuine link unofficial.

The shipped list is `ticketmundo.com.ve`, `rawayana.com`, `58-nation.com` and `seated.com`.
`dondeeselafter.com` is deliberately absent: it is a third-party aggregator, not an official
source.

### The Grok routine: the narrator, not the tripwire

Two watchers cover the band and they are not interchangeable. This poller is the tripwire —
cheap, every 10 minutes, link-only, and blind to meaning. Grok is the narrator: it reads official
posts logged in, so it can say what a post *means*, and it is the only one of the two that can
read a price table, because Ticketmundo renders zone and fee data client-side.

The routine, hourly at :01 from 07:01 to 23:01 Caracas time:

> Watch for Rawayana's 2027 Venezuela shows, expected in Caracas in early April 2027. Ignore
> other artists and non-Venezuela dates unless they confirm Caracas.
> Check 58 Nation first — Instagram @58nation and 58-nation.com — then Rawayana's X
> (@Rawayana), Instagram (@rawayana) and rawayana.com/tour, then Ticketmundo. A website poller
> also checks those pages every 10 minutes for new links; check them anyway for meaning and
> prices. A duplicate alert is fine, a missed announcement is not. Only official posts count.
> Stay quiet unless something important comes out: the date or venue, when sales start, or
> tickets going on sale. Start every alert message with the word TICKETS — that word is what
> buzzes my wrist.
> When tickets go on sale, send every Caracas zone with base price, service fees and total per
> ticket, plus the official buy link. If prices are not published yet, say so; never guess. Flag
> any link that is not on an official domain (ticketmundo.com.ve, rawayana.com, 58-nation.com)
> as NOT OFFICIAL and do not present it as the buy link. Never buy, log in, join a queue or
> contact anyone.

**Wrist delivery (Android):** Grok's Android push does not arrive on this phone — messages only sync when the app is opened — so the routine must also fetch the Cloudflare relay in `cloudflare/grok-relay/README.md`, which forwards the alert to Telegram (bot token in Cloudflare secrets, never in Grok's prompt). Grok fetching an arbitrary URL, including percent-encoded dynamic text, was verified on 2026-12-11. With the relay, the `TICKETS` keyword rule lives on the **Telegram app** in Air Relay instead of the Grok app.

Why that order:

- **58 Nation first.** They are the official Venezuelan producer, so their announcement is the
  source of truth and it usually lands before the band reposts it.
- **The band second.** `rawayana.com/tour` serves the same body as the homepage — treat them as
  one page, not two.
- **Ticketmundo last.** It is the sales platform: it moves when sales open, not when the show is
  announced.

**Overlap is deliberate, so expect the occasional double alert.** Grok also watches
`58-nation.com` and Ticketmundo, which this poller already watches, and dedupe is per-watcher.
On announcement day, one buzz from each path is normal. Keep them distinguishable in Air Relay:
keyword `TICKETS` on the **Telegram app** (via the grok-relay Worker), and the plain **ntfy app** rule for this poller.

**`TICKETS` as the first word is the wrist contract.** Air Relay fires the Grok rule only on
that keyword, so every other Grok message stays silent on your wrist by construction. And the
hourly window is a real gap: an announcement at 02:00 Caracas waits until 07:01.

**What Grok must not do.** Never buy, log in, join a queue or contact anyone. The buzz only
tells you to open the link; buying stays manual, always.

### Seeding (first run only)

The Seated API already lists Panama and San Jose, and the sites already contain ticket words.
Seeding marks all of that as seen without alerting, so only *new* Caracas content buzzes.
Locally: `python ticket_buzz.py run --once --seed --config config.gh.json` (set
`TICKET_BUZZ_NTFY_TOPIC` in your shell first, any value - seeding publishes nothing).
In GitHub Actions: tick `seed` on the first manual run.

### Latency, honestly

Websites: up to ~10 min of cron-tick wait (Cloudflare dispatcher, `*/10`) + the ~35 s of
dispatch, runner setup and poll measured in `cloudflare/README-dispatcher.md` + seconds to your
wrist, so roughly 11 min worst case. That is the accepted trade for 10x fewer dispatches than a
per-minute cron. Social: the Grok routine
runs hourly between 07:01 and 23:01 Caracas, so worst case is ~60 min inside that window and
nothing at all overnight. If the drop is announced on Instagram first, Grok is the bottleneck,
not the band — tightening that schedule (if your Grok plan allows) is worth more than anything
else here. Grok reports the Caracas zone/price breakdown; this poller's buzz only tells you to
open the link, and buying stays manual on purpose.

## Scheduling on Windows

Task Scheduler -> Create Task -> Trigger: repeat every 1 minute -> Action: start `run-once.bat`
with *Start in* set to this folder. The script's own `run` loop is simpler if the machine is
always on: `python ticket_buzz.py run --config config.json`.

This keeps the PC in the loop: if it is off or asleep, nothing polls.

## Running in the cloud instead (GitHub Actions)

So the PC does not need to stay on, this folder is also a ready-made GitHub repository:

- `.github/workflows/poll.yml` - runs only when dispatched: by the Cloudflare cron in
  `cloudflare/` every 10 minutes, or manually from the Actions tab. There is deliberately
  no native GitHub `schedule:` cron - it fired 0 of the last 100 runs when checked on
  2026-12-11, so it was removed instead of kept as a fallback that never fires.
- `config.gh.json` - committed config with an **empty** topic on purpose.
- `state/seen.json` - seen-item state. The workflow commits it back after a run that notified,
  so the same ticket is never alerted twice.

Setup, once:

1. Edit `config.gh.json`: replace the `example.com` source with the band's real tour page / social
   URLs and tune the regex to your signal words.
2. Push **this folder's contents** as the repository root (so `.github/workflows/` sits at the top
   level) to the `main` branch. Do not force-add `config.json` - it is gitignored and holds a real
   local topic.
3. In the repo: **Settings -> Secrets and variables -> Actions -> New repository secret**,
   name `NTFY_TOPIC`, value = the topic you subscribed to in the ntfy app on your phone.
   The workflow passes it in as `TICKET_BUZZ_NTFY_TOPIC`, which overrides the empty file value.
   That is the whole point: the secret never exists in git.
4. **Actions tab -> ticket-buzz -> Run workflow, with `seed` ticked, once.** Seeding records
   everything already published (e.g. the Panama and San Jose dates already in the Seated API)
   as seen, so your first real run does not buzz you for old news. A missing/wrong secret fails
   loudly (exit 2) instead of silently not buzzing. Then run it once more without `seed` and
   with `test-notify` locally to prove the wrist path.

**Verify the wrist path properly, once.** `test-notify` proves publishing and read-back; it
proves nothing about delivery. And testing with the ntfy app open always passes, because a
foreground app receives regardless. So close ntfy from recents, lock the screen, put the phone
down, and only then publish — or schedule the push (`X-Delay: 150s`) so it lands while you are
deliberately not touching the phone. Expect the notification and the buzz within seconds, with
the app closed.

Then your PC can be off. What must stay alive is the phone (ntfy instant delivery on, Air Relay
running) within Bluetooth range of the Air.

Caveats, honestly:

- The committed cron is every 10 minutes, and scheduled runs can slip by several minutes under
  load. Your alert latency through this path is ~10 min + a few seconds — the same as the
  Cloudflare dispatcher, which is on a 10-minute cron too. Still far better than a cloud agent
  polling a page every ~15 min.
- The bot commits to `main`, so that branch must accept pushes from the workflow token
  (leave it unprotected).
- If alerts ever stop for weeks, check the Actions tab: GitHub can pause scheduled workflows
  in long-inactive public repos. A manual **Run workflow** click tells you immediately whether
  it is still alive.
- Source failures do not lose tickets: the item is kept and retried next run, and the workflow
  still commits state for anything that did notify.
- A site throttling the poller (HTTP 429) is a warning, not a failure: the run stays green,
  the log shows `[warn] HTTP 429 ...`, and the next run tries that source again. Every other
  HTTP error still fails the run. If one host keeps answering 429, lower the polling rate for
  it instead of ignoring the warning.
- GitHub's scheduler may simply never fire for a given workflow (observed here: zero
  `schedule` runs in the last 100, checked 2026-12-11, so the native cron was removed).
  The external dispatcher in `cloudflare/README-dispatcher.md` — a Cloudflare cron that
  dispatches this workflow every 10 minutes — is the only automatic driver; if dispatch
  runs stop appearing in the Actions tab, the dispatcher itself is broken, not GitHub's
  scheduler. (The workflow's concurrency group serializes runs and seen-state dedupe
  still apply to manual runs overlapping a dispatch.)

## Failure monitoring (opt-in)

Silence should mean "nothing to report", not "the poller died". Set two Actions secrets and
the poller warns you on Telegram after three consecutive unexpected source failures, and
immediately when an ntfy publish fails. Without **both** secrets nothing changes.

Quick path:

1. Create a bot with **@BotFather**, then get your chat id (message the bot, open
   `https://api.telegram.org/bot<token>/getUpdates`).
2. In the repo, go to **Settings -> Secrets and variables -> Actions**: add
   `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
3. Run the workflow once and check that chat.

| Behavior | Detail |
| --- | --- |
| Warning channel | Telegram Bot API directly, so it still works when ntfy is the broken hop |
| Source warning | Third consecutive unexpected failure; one warning per outage (4, 5, ... stay quiet until a success re-arms it) |
| Recovery | A successful fetch resets the streak, so the next outage can warn again |
| Publish warning | First failed ntfy publish; one per outage, reset by the next successful publish |
| Expected DNS miss | With monitoring on, `rawayana.ticketmundo.com.ve` not resolving is a warning, not a failure, and never warns |
| Persistence | `state/health.json`, committed by the workflow like `state/seen.json` |
| Secret handling | Token and chat id come from the environment, are never logged, and never reach state |

Checklist:

- [ ] Both secrets exist; with either one missing, monitoring stays off.
- [ ] `state/health.json` appears after the first recorded failure.

## Automatic Grok webhook delivery (Phase 1, disabled by default)

When explicitly enabled, the GitHub poller wakes Grok's detection-only `Rawayana Watch` webhook **only** on new, relevant Rawayana ticket detections — never on every 10-minute poll.

### Trigger rules & credit-consumption safeguards

| Source (`config.gh.json`) | Policy | Triggers Grok? |
| --- | --- | --- |
| `rawayana.com` | `always` | New Caracas tour row, `REVEAL_AT` change, or `entradas`/`boletos` match (official HTTPS URL only) |
| `seated api caracas` | `always` | New Caracas event in Rawayana's Seated tour API |
| `ticketmundo rawayana landing` | `always` | Only once `rawayana.ticketmundo.com.ve` resolves and serves Rawayana text (expected DNS warnings never trigger) |
| `ticketmundo home landings` / `ticketmundo conciertos landings` | `rawayana` | Only new Ticketmundo landings whose URL/snippet mentions `rawayana` (unrelated concerts like Morat, Los Mesoneros, Lasso stay ntfy-only) |
| `58-nation.com` | `rawayana` | Only matches mentioning `rawayana` (unrelated Caracas shows or generic producer text stay ntfy-only) |
| `dondeeselafter tour` | `never` | Never (third-party aggregator sentinel; also absent from `official_hosts`) |

Always excluded: `hash` (generic page-change) sources, baseline `--seed` runs, `--dry-run` runs, duplicate items, fetch/HTTP/DNS failures, HTTP 429 warnings, expected DNS warnings, and any URL that is not an `https://` URL on `official_hosts`.

### Delivery contract & safety

- **HTTP contract**: `POST <GROK_WEBHOOK_URL>` (`https://` only) with `Content-Type: application/json` and `Authorization: Bearer <GROK_WEBHOOK_KEY>`. Redirects (`3xx`) are never followed. Any `2xx` is accepted. Request timeout is strictly bounded to `1`–`30` seconds (default `15`).
- **Payload**: exact JSON keys `event_id` (`ticket-buzz-<sha1>`), `type` (`"ticket_change"`), `url` (trusted official HTTPS URL only), `source` (configured source name), `detected_at` (UTC ISO-8601), and `note` (poller-authored text — **never** raw scraped content).
- **ntfy independence**: every source poll and every ntfy wrist alert finishes **before** any webhook POST runs. A webhook timeout, HTTP error, or misconfiguration never delays, blocks, or duplicates ntfy alerts and never causes exit code 2. Conversely, an ntfy failure does not block Grok delivery, and webhook deduplication prevents duplicates when ntfy retries.
- **Retries & persistence**: transient errors (`408`, `429`, `5xx`, network/timeout) retry up to 3 attempts in-run (with `1s`, `2s` backoff) using the exact same `event_id` and `detected_at`. Non-transient errors (`3xx`, other `4xx`, missing/invalid config) do not retry in-run. Unsent events persist in `state/grok_webhook.json` (committed by `.github/workflows/poll.yml`) and retry across up to 6 runs (~1 hour) before expiring.
- **Telegram warnings**: persistent webhook failures (2 consecutive failed runs for transient errors, or run 1 for non-transient errors) send **one** direct Telegram warning per outage via the existing `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` monitor. A successful delivery resets the latch. Secrets and the webhook URL are never written to logs, state files, or Telegram messages.

### Activation & rollback

Automatic delivery ships **disabled by default** (`config.gh.json` sets `"grok_webhook.enabled": false`, and `.github/workflows/poll.yml` reads repository variable `GROK_WEBHOOK_ENABLED`).

- **Activate (no code change)**:
  1. Confirm `GROK_WEBHOOK_URL` and `GROK_WEBHOOK_KEY` exist in **Settings -> Secrets and variables -> Actions -> Secrets**.
  2. Set repository variable `GROK_WEBHOOK_ENABLED` to `true` in **Settings -> Secrets and variables -> Actions -> Variables** (or `gh variable set GROK_WEBHOOK_ENABLED --body true -R samuelpalacioss/ticket-buzz`).
- **Roll back immediately (no code change)**:
  - Set `GROK_WEBHOOK_ENABLED` to `false` or delete the variable (`gh variable delete GROK_WEBHOOK_ENABLED -R samuelpalacioss/ticket-buzz`). All automatic webhook POSTs stop on the very next run while ntfy alerts, Telegram failure monitoring, the hourly Grok heartbeat, and `.github/workflows/grok-webhook-test.yml` continue unchanged.
