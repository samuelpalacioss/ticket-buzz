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

Tests: `python -m unittest test_ticket_buzz -v` (16 tests, no network access needed).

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
| `rawayana.com` (incl. reveal timers in the page code), the Seated tour API, `dondeeselafter.com/rawayana-tour`, Ticketmundo landing links on the homepage **and** the conciertos tab (+ a `hash` fallback there), `58-nation.com` | This poller, every minute via the Cloudflare dispatcher | ntfy push -> Air Relay "ntfy app" rule |
| X `@Rawayana`, Instagram `@rawayana`, Instagram `@58nation` | Grok only | Grok message -> Grok app push -> Air Relay "Grok app" keyword rule |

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

### Tell the Grok routine two things

Paste this into the routine that checks at :01 and :31:

> Watch only X (@Rawayana) and Instagram (@rawayana, @58nation). The websites are covered by
> another watcher every 5 minutes, so ignore them to avoid duplicate alerts. If you find a
> ticket/buy link for Caracas, start your message to me with the word TICKETS and include the
> link. Do not check prices unless I ask.

Then in Air Relay, add a keyword rule on the **Grok app**: keyword `TICKETS`, strongest pattern.
Every other Grok message stays silent on the wrist; only ticket finds buzz. The websites path
uses the **ntfy app** rule instead, since those alerts arrive as ntfy notifications.

### Seeding (first run only)

The Seated API already lists Panama and San Jose, and the sites already contain ticket words.
Seeding marks all of that as seen without alerting, so only *new* Caracas content buzzes.
Locally: `python ticket_buzz.py run --once --seed --config config.gh.json` (set
`TICKET_BUZZ_NTFY_TOPIC` in your shell first, any value - seeding publishes nothing).
In GitHub Actions: tick `seed` on the first manual run.

### Latency, honestly

Websites: ~1 min (Cloudflare cron dispatcher) + seconds to your wrist. Social: your Grok
cadence at :01/:31 means up to ~30 min worst case. If the drop is announced on Instagram first,
Grok is the bottleneck, not the band - tightening that schedule (if your Grok plan allows) is
worth more than anything else here. The buzz only tells you to open the link; checking Caracas
zones and prices and buying stays manual, on purpose.

## Scheduling on Windows

Task Scheduler -> Create Task -> Trigger: repeat every 1 minute -> Action: start `run-once.bat`
with *Start in* set to this folder. The script's own `run` loop is simpler if the machine is
always on: `python ticket_buzz.py run --config config.json`.

This keeps the PC in the loop: if it is off or asleep, nothing polls.

## Running in the cloud instead (GitHub Actions)

So the PC does not need to stay on, this folder is also a ready-made GitHub repository:

- `.github/workflows/ticket-buzz.yml` - runs every 5 minutes (`*/5 * * * *`, GitHub's minimum)
  plus manual runs from the Actions tab.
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

- 5 minutes is GitHub's floor, and scheduled runs can slip by several minutes under load.
  Your alert latency is now ~5 min + a few seconds, instead of 60-120 s locally. Still far
  better than a cloud agent polling a web page every ~15 minutes.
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
  `schedule` runs). If runs don't appear on their own, use the external dispatcher in
  `cloudflare/README-dispatcher.md` — a Cloudflare cron that dispatches this workflow
  every minute. The native cron is left in place; double-firing is harmless
  (concurrency group + seen-state dedupe).
