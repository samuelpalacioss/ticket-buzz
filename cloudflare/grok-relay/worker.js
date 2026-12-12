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
//
// Contract: GET /grok-heartbeat?k=<RELAY_KEY>
//   - silent liveness ping from the hourly Grok routine; answers 200, sends nothing.
//   - with the optional GROK_STATE KV binding it also records the heartbeat.
//
// Optional watchdog (opt-in): a cron at :31 checks that the :01 Grok run showed
// up and, after two consecutive missed checks inside the 07:01-23:01 Caracas
// schedule, sends one Telegram warning per outage. A heartbeat clears the outage.

const MAX_TEXT = 4000; // Telegram sendMessage limit is 4096 chars.

const HOUR_MS = 3_600_000;
const CARACAS_OFFSET_MS = -4 * HOUR_MS; // America/Caracas is fixed UTC-4, no DST.
const SCHEDULE_START_HOUR = 7; // first check 07:01 Caracas
const SCHEDULE_END_HOUR = 23; // last check 23:01 Caracas
const MISSES_BEFORE_ALERT = 2;
const STATE_KEY = "grok-heartbeat";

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

// The hourly check this watchdog run is responsible for: this Caracas hour's
// :01, expressed in epoch ms, plus the local hour used for schedule bounds.
function caracasSlot(nowMs) {
  const shifted = nowMs + CARACAS_OFFSET_MS;
  const hourStart = shifted - (shifted % HOUR_MS);
  return {
    hour: new Date(hourStart).getUTCHours(),
    slotMs: hourStart + 60_000 - CARACAS_OFFSET_MS,
  };
}

function watchdogOn(env) {
  return Boolean(env.GROK_STATE) && String(env.GROK_WATCHDOG ?? "").toLowerCase() === "on";
}

async function readState(env) {
  const state = await env.GROK_STATE.get(STATE_KEY, "json");
  return state && typeof state === "object" ? state : null;
}

async function writeState(env, state) {
  await env.GROK_STATE.put(STATE_KEY, JSON.stringify(state));
}

async function sendTelegram(env, text) {
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) {
    console.error("grok relay not configured: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing");
    return { ok: false, status: 500 };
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
    return { ok: false, status: 502 };
  }

  if (!res.ok) {
    console.error(`telegram send failed ${res.status}: ${(await res.text()).slice(0, 300)}`);
    return { ok: false, status: 502 };
  }

  return { ok: true, status: 200 };
}

async function heartbeat(env) {
  const nowMs = Date.now();
  if (!env.GROK_STATE) {
    // Watchdog not opted in yet: accept the ping so the Grok prompt stays valid.
    console.warn("grok heartbeat received but GROK_STATE KV is not bound; nothing stored");
    return new Response("ok", { status: 200 });
  }

  const prev = (await readState(env)) ?? {};
  await writeState(env, {
    lastOk: nowMs,
    lastSlot: typeof prev.lastSlot === "number" ? prev.lastSlot : caracasSlot(nowMs).slotMs,
    misses: 0,
    alerted: false,
  });
  return new Response("ok", { status: 200 });
}

function watchdogText(misses, lastOk) {
  const last =
    typeof lastOk === "number"
      ? `${new Date(lastOk).toISOString().slice(0, 16).replace("T", " ")} UTC`
      : "never";
  return `TICKETS Grok watchdog: ${misses} missed hourly heartbeats in a row (last heartbeat ${last}). Check the Rawayana Watch routine.`;
}

async function runWatchdog(env, nowMs) {
  if (!watchdogOn(env)) return;

  const { hour, slotMs } = caracasSlot(nowMs);
  if (hour < SCHEDULE_START_HOUR || hour > SCHEDULE_END_HOUR) return; // overnight: nothing is scheduled

  const prev = await readState(env);
  if (!prev) {
    // Cold start: adopt a healthy baseline so a fresh deploy never alerts falsely.
    await writeState(env, { lastOk: nowMs, lastSlot: slotMs, misses: 0, alerted: false });
    return;
  }

  // Only an immediately preceding scheduled hour extends an outage; a gap
  // (overnight, paused cron) starts the count over instead of faking two misses.
  const adjacent = slotMs - Number(prev.lastSlot) === HOUR_MS;
  const misses = adjacent ? Number(prev.misses) || 0 : 0;
  const lastOk = typeof prev.lastOk === "number" ? prev.lastOk : null;

  if (lastOk !== null && lastOk >= slotMs) {
    await writeState(env, { lastOk, lastSlot: slotMs, misses: 0, alerted: false });
    return;
  }

  const nextMisses = misses + 1;
  if (nextMisses < MISSES_BEFORE_ALERT || prev.alerted) {
    await writeState(env, { lastOk, lastSlot: slotMs, misses: nextMisses, alerted: Boolean(prev.alerted) });
    return;
  }

  // One alert per outage; a failed send stays unmarked so the next run retries.
  const sent = await sendTelegram(env, watchdogText(nextMisses, lastOk));
  await writeState(env, { lastOk, lastSlot: slotMs, misses: nextMisses, alerted: sent.ok });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname !== "/grok-alert" && url.pathname !== "/grok-heartbeat") return notFound();
    if (request.method !== "GET") return notFound();
    if (!keyMatches(url.searchParams.get("k"), env.RELAY_KEY)) return notFound();

    if (url.pathname === "/grok-heartbeat") return heartbeat(env);

    const text = (url.searchParams.get("text") ?? "").trim();
    if (!/^TICKETS\b/i.test(text)) {
      return new Response("alert text must start with TICKETS", { status: 400 });
    }

    const sent = await sendTelegram(env, text);
    if (sent.ok) return new Response("ok", { status: 200 });
    return new Response(sent.status === 500 ? "relay not configured" : "relay failed", {
      status: sent.status,
    });
  },

  async scheduled(controller, env) {
    const nowMs = typeof controller?.scheduledTime === "number" ? controller.scheduledTime : Date.now();
    await runWatchdog(env, nowMs);
  },
};
