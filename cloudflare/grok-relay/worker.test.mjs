// Tests for the Grok -> Telegram relay Worker: what it forwards, what it
// refuses, and what it must never expose. Run: node --test cloudflare/grok-relay/worker.test.mjs
import assert from "node:assert/strict";
import test from "node:test";

import worker from "./worker.js";

function stubFetch(reply) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url: String(url), init });
    return reply(String(url), init);
  };
  return calls;
}

function env(overrides = {}) {
  return {
    RELAY_KEY: "test-relay-key",
    TELEGRAM_BOT_TOKEN: "123456:test-bot-token",
    TELEGRAM_CHAT_ID: "42424242",
    ...overrides,
  };
}

function alertRequest({ key = "test-relay-key", text = "TICKETS Caracas on sale, see link", path = "/grok-alert" } = {}) {
  const params = new URLSearchParams({ k: key, text });
  return new Request(`https://relay.example${path}?${params}`);
}

test("a valid alert is forwarded to Telegram exactly once", async () => {
  const calls = stubFetch(() => new Response("{}", { status: 200 }));

  const res = await worker.fetch(alertRequest(), env());

  assert.equal(res.status, 200);
  assert.equal(calls.length, 1);
  const [call] = calls;
  assert.equal(call.url, "https://api.telegram.org/bot123456:test-bot-token/sendMessage");
  assert.equal(call.init.method, "POST");
  assert.deepEqual(JSON.parse(call.init.body), {
    chat_id: "42424242",
    text: "TICKETS Caracas on sale, see link",
  });
});

test("a wrong key gets a plain 404 and sends nothing", async () => {
  const calls = stubFetch(() => new Response("{}", { status: 200 }));

  const res = await worker.fetch(alertRequest({ key: "wrong-key" }), env());

  assert.equal(res.status, 404);
  assert.equal(calls.length, 0);
});

test("any other path gets a plain 404 and sends nothing", async () => {
  const calls = stubFetch(() => new Response("{}", { status: 200 }));

  const res = await worker.fetch(alertRequest({ path: "/health" }), env());

  assert.equal(res.status, 404);
  assert.equal(calls.length, 0);
});

test("text that does not start with TICKETS is refused", async () => {
  const calls = stubFetch(() => new Response("{}", { status: 200 }));

  const res = await worker.fetch(alertRequest({ text: "hello there" }), env());

  assert.equal(res.status, 400);
  assert.equal(calls.length, 0);
});

test("empty text is refused", async () => {
  const calls = stubFetch(() => new Response("{}", { status: 200 }));

  const res = await worker.fetch(alertRequest({ text: "   " }), env());

  assert.equal(res.status, 400);
  assert.equal(calls.length, 0);
});

test("a Telegram failure surfaces as 502, not a silent ok", async () => {
  const calls = stubFetch(() => new Response('{"ok":false,"description":"chat not found"}', { status: 400 }));

  const res = await worker.fetch(alertRequest(), env());

  assert.equal(res.status, 502);
  assert.equal(calls.length, 1);
});

test("without Telegram secrets the relay refuses instead of calling Telegram", async () => {
  const calls = stubFetch(() => new Response("{}", { status: 200 }));

  const res = await worker.fetch(alertRequest(), env({ TELEGRAM_BOT_TOKEN: undefined }));

  assert.equal(res.status, 500);
  assert.equal(calls.length, 0);
});

test("only GET is accepted", async () => {
  const calls = stubFetch(() => new Response("{}", { status: 200 }));
  const params = new URLSearchParams({ k: "test-relay-key", text: "TICKETS hi" });
  const req = new Request(`https://relay.example/grok-alert?${params}`, { method: "POST" });

  const res = await worker.fetch(req, env());

  assert.equal(res.status, 404);
  assert.equal(calls.length, 0);
});

// --- heartbeat + watchdog -------------------------------------------------

const STATE_KEY = "grok-heartbeat";
const okReply = () => new Response("{}", { status: 200 });

function fakeKV(initial = {}) {
  const store = new Map(Object.entries(initial));
  return {
    store,
    async get(key, type) {
      const raw = store.get(key);
      if (raw === undefined) return null;
      return type === "json" ? JSON.parse(raw) : raw;
    },
    async put(key, value) {
      store.set(key, value);
    },
  };
}

// Epoch ms for a wall-clock time in Caracas (UTC-4, no DST).
function caracas(hour, minute = 0, day = 15) {
  return Date.UTC(2025, 0, day, hour + 4, minute);
}

function watchdogEnv(kv) {
  return env({ GROK_WATCHDOG: "on", GROK_STATE: kv });
}

function stateOf(kv) {
  return JSON.parse(kv.store.get(STATE_KEY));
}

function seeded(state) {
  return fakeKV({ [STATE_KEY]: JSON.stringify(state) });
}

async function tick(when, overrides, reply = okReply) {
  const calls = stubFetch(reply);
  await worker.scheduled({ scheduledTime: when, cron: "31 * * * *" }, overrides);
  return calls;
}

function heartbeatRequest({ key = "test-relay-key" } = {}) {
  return new Request(`https://relay.example/grok-heartbeat?k=${encodeURIComponent(key)}`);
}

test("a heartbeat is silent, answers 200, and resets the stored state", async () => {
  const calls = stubFetch(okReply);
  const kv = fakeKV();

  assert.equal((await worker.fetch(heartbeatRequest(), env({ GROK_STATE: kv }))).status, 200);
  assert.equal(calls.length, 0); // silent: no Telegram message
  const state = stateOf(kv);
  assert.equal(typeof state.lastOk, "number");
  assert.equal(state.misses, 0);
  assert.equal(state.alerted, false);

  // Watchdog not opted in yet: still 200 so the Grok prompt stays valid.
  assert.equal((await worker.fetch(heartbeatRequest(), env())).status, 200);
  assert.equal(calls.length, 0);
});

test("a heartbeat with the wrong key is a 404 and stores nothing", async () => {
  const calls = stubFetch(okReply);
  const kv = fakeKV();

  const res = await worker.fetch(heartbeatRequest({ key: "wrong-key" }), env({ GROK_STATE: kv }));

  assert.equal(res.status, 404);
  assert.equal(calls.length, 0);
  assert.equal(kv.store.size, 0);
});

test("the first watchdog run on a cold state seeds a baseline and sends nothing", async () => {
  const kv = fakeKV();

  const calls = await tick(caracas(8, 31), watchdogEnv(kv));

  assert.equal(calls.length, 0); // no false startup alert
  assert.equal(stateOf(kv).misses, 0);
  assert.equal(stateOf(kv).alerted, false);
});

test("one missed check stays silent, two in a row alert once per outage", async () => {
  const kv = seeded({ lastOk: caracas(6, 3), lastSlot: caracas(7, 1), misses: 0, alerted: false });
  const watch = watchdogEnv(kv);

  assert.equal((await tick(caracas(8, 31), watch)).length, 0);
  assert.equal(stateOf(kv).misses, 1);

  const alert = await tick(caracas(9, 31), watch);
  assert.equal(alert.length, 1);
  const body = JSON.parse(alert[0].init.body);
  assert.equal(body.chat_id, "42424242");
  assert.match(body.text, /^TICKETS Grok watchdog: 2 missed hourly heartbeats/);
  assert.equal(stateOf(kv).alerted, true);

  assert.equal((await tick(caracas(10, 31), watch)).length, 0); // same outage: no repeat
  assert.equal(stateOf(kv).misses, 3);
});

test("a heartbeat clears the outage so the next single miss stays silent", async () => {
  const kv = seeded({ lastOk: caracas(6, 3), lastSlot: caracas(9, 1), misses: 2, alerted: true });
  const watch = watchdogEnv(kv);
  const realNow = Date.now;

  try {
    Date.now = () => caracas(9, 40);
    assert.equal((await worker.fetch(heartbeatRequest(), watch)).status, 200);
    assert.equal(stateOf(kv).alerted, false);
  } finally {
    Date.now = realNow;
  }

  assert.equal((await tick(caracas(11, 31), watch)).length, 0);
  assert.equal(stateOf(kv).misses, 1);
});

test("outside the 07:01-23:01 Caracas schedule nothing is sent and state is frozen", async () => {
  const night = JSON.stringify({ lastOk: caracas(23, 3), lastSlot: caracas(23, 1), misses: 0, alerted: false });
  const kv = fakeKV({ [STATE_KEY]: night });

  assert.equal((await tick(caracas(3, 31), watchdogEnv(kv))).length, 0); // no checks are scheduled at night
  assert.equal(kv.store.get(STATE_KEY), night);

  // A schedule gap must not turn one missed check into two.
  const gap = seeded({ lastOk: caracas(23, 3, 15), lastSlot: caracas(23, 1, 15), misses: 1, alerted: false });
  assert.equal((await tick(caracas(7, 31, 16), watchdogEnv(gap))).length, 0);
  assert.equal(stateOf(gap).misses, 1);
});

test("the watchdog is opt-in: without GROK_WATCHDOG=on or KV it stores and sends nothing", async () => {
  const kv = fakeKV();

  assert.equal((await tick(caracas(8, 31), env({ GROK_STATE: kv }))).length, 0);
  assert.equal(kv.store.size, 0);
  assert.equal((await tick(caracas(8, 31), env({ GROK_WATCHDOG: "on" }))).length, 0);
});

test("a failed watchdog alert is retried on the next run, not marked as sent", async () => {
  const kv = seeded({ lastOk: caracas(6, 3), lastSlot: caracas(7, 1), misses: 1, alerted: false });
  const watch = watchdogEnv(kv);

  const failed = await tick(caracas(8, 31), watch, () => new Response('{"ok":false}', { status: 502 }));
  assert.equal(failed.length, 1);
  assert.equal(stateOf(kv).alerted, false);

  assert.equal((await tick(caracas(9, 31), watch)).length, 1);
  assert.equal(stateOf(kv).alerted, true);
});

test("the alert path still forwards once and leaves the watchdog state alone", async () => {
  const calls = stubFetch(okReply);
  const kv = fakeKV();

  const res = await worker.fetch(alertRequest(), env({ GROK_WATCHDOG: "on", GROK_STATE: kv }));

  assert.equal(res.status, 200);
  assert.equal(calls.length, 1);
  assert.equal(kv.store.size, 0);
});
