# Grok → Telegram relay (Cloudflare Worker)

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
```

A text that does not start with `TICKETS` gets a 400; a wrong key gets a
plain 404. Nothing is sent in either case.

## Security notes

- Leaked relay key: worst case is someone spamming ticket alerts to you.
  Rotate it with `wrangler secret put RELAY_KEY` and update Grok's prompt.
- Leaked bot token: revoke it via BotFather (`/revoke`) and set the new one
  with `wrangler secret put TELEGRAM_BOT_TOKEN`.

Tests (no network, no deploy): `node --test cloudflare/grok-relay/worker.test.mjs`
