// ticket-buzz Grok relay: Grok routine -> this Worker -> Telegram bot -> phone -> wrist.
//
// Why this exists: the Grok Android app's push notifications do not arrive on
// the user's phone (messages only sync when the app is opened), so Air Relay
// has no Grok notification to relay to the Fitbit Air. But the Grok routine
// CAN fetch an arbitrary URL (verified 2026-12-11 with httpbin probes), so
// the routine fetches this endpoint and this Worker calls Telegram's Bot API
// server-side. The bot token lives only in Cloudflare secrets - Grok's prompt
// holds just the shared relay key, whose only power is triggering alerts.
//
// Contract: GET /grok-alert?k=<RELAY_KEY>&text=<url-encoded alert>
//   - text must start with the word TICKETS (the wrist contract), else 400.
//   - wrong key or path: plain 404, nothing is sent.

const MAX_TEXT = 4000; // Telegram sendMessage limit is 4096 chars.

function keyMatches(provided, expected) {
  if (typeof provided !== "string" || typeof expected !== "string" || !expected) return false;
  if (provided.length !== expected.length) return false;
  let diff = 0;
  for (let i = 0; i < provided.length; i++) {
    diff |= provided.charCodeAt(i) ^ expected.charCodeAt(i);
  }
  return diff === 0;
}

function notFound() {
  return new Response("not found", { status: 404 });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method !== "GET" || url.pathname !== "/grok-alert") return notFound();
    if (!keyMatches(url.searchParams.get("k"), env.RELAY_KEY)) return notFound();

    const text = (url.searchParams.get("text") ?? "").trim();
    if (!/^TICKETS\b/i.test(text)) {
      return new Response("alert text must start with TICKETS", { status: 400 });
    }

    if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) {
      console.error("grok relay not configured: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing");
      return new Response("relay not configured", { status: 500 });
    }

    let res;
    try {
      res = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        // Plain text on purpose: prices and links contain markdown-significant
        // characters that would break parse_mode formatting.
        body: JSON.stringify({ chat_id: env.TELEGRAM_CHAT_ID, text: text.slice(0, MAX_TEXT) }),
      });
    } catch (err) {
      console.error(`telegram send unreachable: ${err}`);
      return new Response("relay failed", { status: 502 });
    }

    if (!res.ok) {
      console.error(`telegram send failed ${res.status}: ${(await res.text()).slice(0, 300)}`);
      return new Response("relay failed", { status: 502 });
    }

    return new Response("ok", { status: 200 });
  },
};
