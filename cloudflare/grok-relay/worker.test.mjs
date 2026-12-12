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
