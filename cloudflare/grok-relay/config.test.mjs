// Config guard: wrangler.toml is the only deploy source for this Worker, so the
// production watchdog bindings must live in it rather than in a temporary
// config that only exists on someone's machine. A plain `wrangler deploy` that
// drops the KV binding silently disables missed-check alerts.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const CONFIG_PATH = fileURLToPath(new URL("./wrangler.toml", import.meta.url));

// The namespace that currently holds the live heartbeat state. A different id
// would make the watchdog read an empty namespace and lose the outage counters.
const PRODUCTION_KV_ID = "035a52820fde4fb1be4654b3c4daed3e";

// Only what Wrangler would actually apply: commented-out lines are inert.
function activeConfig() {
  return readFileSync(CONFIG_PATH, "utf8")
    .split("\n")
    .filter((line) => !line.trimStart().startsWith("#"))
    .join("\n");
}

test("the committed config binds the production heartbeat state store", () => {
  const config = activeConfig();
  assert.match(config, /^\[\[kv_namespaces\]\]$/m, "GROK_STATE binding is commented out");
  assert.match(config, /^binding = "GROK_STATE"$/m);
  const id = config.match(/^id = "([^"]*)"$/m)?.[1];
  assert.equal(id, PRODUCTION_KV_ID, "a different KV id would orphan the live heartbeat state");
});

test("the committed config enables the watchdog and its hourly tick", () => {
  const config = activeConfig();
  assert.match(config, /^\[vars\]$/m);
  assert.match(config, /^GROK_WATCHDOG = "on"$/m);
  assert.match(config, /^\[triggers\]$/m);
  assert.match(config, /^crons = \["31 \* \* \* \*"\]$/m);
});

test("no secrets are committed next to the bindings", () => {
  const config = activeConfig();
  for (const secret of ["RELAY_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]) {
    assert.doesNotMatch(config, new RegExp(`^${secret}\\s*=`, "mi"));
  }
});
