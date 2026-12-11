// Tests for the dispatcher Worker: what it sends to GitHub, when it alerts the
// phone, and what it must never expose. Run: node --test cloudflare/worker.test.mjs
import assert from "node:assert/strict";
import test from "node:test";

import worker from "./worker.js";

const HOURLY = Date.UTC(2026, 11, 11, 13, 0, 0); // :00 tick, alerting allowed
const OFF_HOUR = Date.UTC(2026, 11, 11, 13, 7, 0); // :07 tick, throttled

function stubFetch(reply) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url: String(url), init });
    return reply(String(url), init);
  };
  calls.push = calls.push.bind(calls);
  return calls;
}

function env(overrides = {}) {
  return { GH_TOKEN: "gh-token-value", NTFY_TOPIC: "tix-test-topic", ...overrides };
}

function isDispatch(url) {
  return url.includes("/actions/workflows/poll.yml/dispatches");
}

test("a healthy run dispatches the workflow and says nothing else", async () => {
  const calls = stubFetch(() => new Response(null, { status: 204 }));

  await worker.scheduled({ scheduledTime: HOURLY }, env());

  assert.equal(calls.length, 1, "exactly one request, no alert");
  const [call] = calls;
  assert.ok(isDispatch(call.url), `dispatched the wrong URL: ${call.url}`);
  assert.equal(call.init.method, "POST");
  assert.equal(call.init.headers.Authorization, "Bearer gh-token-value");
  assert.deepEqual(JSON.parse(call.init.body), { ref: "main", inputs: { seed: "false" } });
});

test("an expired token alerts the phone with the status and still fails the run", async () => {
  const calls = stubFetch((url) =>
    isDispatch(url)
      ? new Response('{"message":"Bad credentials"}', { status: 401 })
      : new Response("ok", { status: 200 }),
  );

  await assert.rejects(
    worker.scheduled({ scheduledTime: HOURLY }, env()),
    /GitHub dispatch failed: 401/,
  );

  assert.equal(calls.length, 2, "the dispatch plus one alert");
  const alert = calls[1];
  assert.equal(alert.url, "https://ntfy.sh/tix-test-topic");
  assert.equal(alert.init.headers.Title, "ticket-buzz dispatcher FAILED");
  assert.match(alert.init.body, /401/);
  assert.match(alert.init.body, /Bad credentials/);
});

test("a sustained breakage alerts once an hour, not once a minute", async () => {
  const calls = stubFetch((url) =>
    isDispatch(url) ? new Response("nope", { status: 500 }) : new Response("ok", { status: 200 }),
  );

  await assert.rejects(worker.scheduled({ scheduledTime: OFF_HOUR }, env()), /failed: 500/);

  assert.equal(calls.length, 1, "a throttled tick must not publish an alert");
});

test("without a topic the run still fails, and nothing is published", async () => {
  const calls = stubFetch((url) =>
    isDispatch(url) ? new Response("nope", { status: 500 }) : new Response("ok", { status: 200 }),
  );

  await assert.rejects(
    worker.scheduled({ scheduledTime: HOURLY }, env({ NTFY_TOPIC: undefined })),
    /failed: 500/,
  );

  assert.equal(calls.length, 1, "no topic means no alert request");
});

test("an unreachable GitHub alerts instead of dying silently", async () => {
  const calls = stubFetch((url) => {
    if (isDispatch(url)) throw new Error("network down");
    return new Response("ok", { status: 200 });
  });

  await assert.rejects(worker.scheduled({ scheduledTime: HOURLY }, env()), /network down/);

  assert.equal(calls.length, 2);
  assert.match(calls[1].init.body, /unreachable/);
});

test("the HTTP surface stays closed", async () => {
  const calls = stubFetch(() => new Response("nope", { status: 500 }));

  const res = await worker.fetch();

  assert.equal(res.status, 404);
  assert.equal(calls.length, 0, "a public request must never dispatch");
});
