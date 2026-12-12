# Grok → Telegram relay (Cloudflare Worker)

Two endpoints, one shared key: `/grok-alert` forwards a `TICKETS …` message to
Telegram; `/grok-heartbeat` is a silent liveness ping. An **opt-in** hourly
watchdog warns you when the Grok routine stops checking in.

Why: the Grok Android app's push notifications never arrive on the phone
(messages only sync when the app is opened), so Air Relay has no Grok
notification to relay to the Fitbit Air. But the Grok routine **can fetch an
arbitrary URL** — verified 2026-12-11 (httpbin probes returned exactly what
was requested, including percent-encoded dynamic text). So the routine
fetches this Worker, and the Worker calls Telegram's Bot API server-side.

```
Grok routine (fetch) -> this Worker -> Telegram Bot API -> Telegram app
  -> Air Relay ("TICKETS" keyword rule) -> wrist
```

The BotFather bot token lives only in Cloudflare secrets. Grok's prompt holds
just a shared relay key, whose only power is triggering alerts to you.

## Setup (secrets are entered by you, in your terminal — never in chat)

1. **Create the bot:** Telegram → @BotFather → `/newbot`. Message the bot
   `/start` once so it may write to you.
2. **Get your chat id:** open (locally, privately — the URL contains your
   token) `https://api.telegram.org/bot<TOKEN>/getUpdates` and find
   `result[].message.chat.id`.
3. **Set the three secrets:**

   ```bash
   cd cloudflare/grok-relay
   npx wrangler secret put RELAY_KEY            # e.g. output of: openssl rand -hex 16
   npx wrangler secret put TELEGRAM_BOT_TOKEN   # from BotFather
   npx wrangler secret put TELEGRAM_CHAT_ID     # from getUpdates, step 2
   ```

4. **Deploy:**

   ```bash
   npx wrangler deploy
   ```

   Note the deployed URL (looks like
   `https://ticket-buzz-grok-relay.<account>.workers.dev`).

## Tell Grok (add this line to the Rawayana Watch routine)

Fill in your Worker URL and relay key in the Grok UI yourself. Do not paste
either the bot token or the key into any chat here.

> When you send a TICKETS alert, first fetch this URL with the alert text
> URL-encoded as the `text` value (the text must start with the word
> TICKETS): `https://<your-worker>/grok-alert?k=<RELAY_KEY>&text=<URL-encoded alert>`.
> If the fetch fails, say so in the alert — never skip the alert because the
> relay failed.

## Heartbeat watchdog (enabled in config)

`wrangler.toml` ships the watchdog **on** for production: the `GROK_STATE` KV
binding, `GROK_WATCHDOG = "on"` and the `:31` cron are committed, so a plain
`wrangler deploy` from this repository keeps missed-check alerts working. Once
on, the Worker warns you on Telegram when the hourly routine stops
checking in — twice in a row, inside the 07:01–23:01 Caracas schedule.

> The KV `id` in `wrangler.toml` is the namespace holding the live heartbeat
> state: changing it makes the watchdog read an empty namespace and lose the
> outage counters. To deploy without the watchdog (a scratch Worker), comment
> the three blocks back out; `config.test.mjs` fails if you do that by accident.

```
Grok routine (hourly 07:01-23:01 Caracas) -> GET /grok-heartbeat (silent)
                                              |
                       cron :31 -> compare with this hour's :01 check
                                              |
        2 missed checks -> one Telegram warning -> heartbeat clears it
```

### Quick path

1. **Deploy** `wrangler.toml` as committed: the `GROK_STATE` binding, the
   `[vars] GROK_WATCHDOG = "on"` switch and `[triggers] crons = ["31 * * * *"]`
   are already active. Then **add the heartbeat line to the Grok routine**.
2. **Verify** with the curl in [Test](#test): expect `ok` and no Telegram
   message, then a warning the first morning the routine misses two checks.
3. **Deploying to a different account?** Create your own namespace
   (`npx wrangler kv namespace create GROK_STATE`) and paste the printed id over
   the committed one — the committed id belongs to the account already running
   this Worker.

### Exact line to append to the Grok routine prompt

> Keep the current schedule and TICKETS alert rules unchanged. After each
> completed hourly check (07:01–23:01 Caracas), including checks with no news,
> silently GET `https://<your-worker>/grok-heartbeat?k=<RELAY_KEY>` once.
> Use the same private host and key as the alert URL. Never echo the key.
> Do not send a heartbeat for an incomplete check. Send real alerts first;
> never use /grok-alert for a heartbeat. Record heartbeat failures only in
> the routine’s run history, not as ticket announcements.

### Behavior

| Situation | What happens |
|-----------|--------------|
| Heartbeat inside the schedule | State reset to healthy; nothing sent |
| One missed hourly check | Counted, still silent |
| Two missed hourly checks in a row | One Telegram warning per outage |
| Outage continues | Still counted, no repeat warning |
| Heartbeat returns | Outage cleared, next warning needs two new misses |
| 00:01–06:01 Caracas (no checks scheduled) | Watchdog stays silent, counters frozen |
| First run with empty KV | Baseline seeded, never alerts at startup |
| Telegram send fails | Not marked as sent, retried at the next `:31` |

Schedule math: Caracas is a fixed UTC-4 (no DST), so `31 * * * *` is `:31`
local too, and the watchdog expects this hour's `:01` heartbeat.

### Checklist

- [ ] `wrangler.toml` still binds `GROK_STATE` to the live namespace id.
- [ ] `GROK_WATCHDOG = "on"` and the `:31` cron still active in `wrangler.toml`.
- [ ] `node --test cloudflare/grok-relay/*.test.mjs` passes (config guard included).
- [ ] Heartbeat curl returns `ok` with no Telegram message.
- [ ] Grok prompt has the heartbeat line above with the real key.
- [ ] Test outage acknowledged once, then cleared by a heartbeat.

## Air Relay side (Telegram rules)

- **Rules → Apps → Telegram:** preset **One pulse low** (base pattern for
  ordinary Telegram messages); optionally enable **Repeat until dismissed**
  at 30 seconds for the ticket alerts.
- **Rules → Keywords → Add keyword:** *When a message contains* `TICKETS` →
  *Then* **Two pulses**.

## Test

```bash
curl "https://<your-worker>/grok-alert?k=<RELAY_KEY>&text=TICKETS%20relay%20test"
# expect: ok  -- plus a Telegram message and a wrist buzz

curl -s "https://<your-worker>/grok-heartbeat?k=<RELAY_KEY>"
# expect: ok  -- and nothing in Telegram (heartbeats are silent)
```

A text that does not start with `TICKETS` gets a 400; a wrong key gets a
plain 404. Nothing is sent in either case.

## Security notes

- Leaked relay key: worst case is someone spamming ticket alerts to you.
  Rotate it with `wrangler secret put RELAY_KEY` and update Grok's prompt.
- Leaked bot token: revoke it via BotFather (`/revoke`) and set the new one
  with `wrangler secret put TELEGRAM_BOT_TOKEN`.

Tests (no network, no deploy): `node --test cloudflare/grok-relay/*.test.mjs`
(`worker.test.mjs` covers behavior, `config.test.mjs` guards the committed
watchdog bindings, cron and the absence of secrets).
