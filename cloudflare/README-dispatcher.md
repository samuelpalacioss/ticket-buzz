# External scheduler (Cloudflare cron dispatcher)

Why: GitHub's own `schedule:` trigger produced **zero runs** for this workflow
(active, correct YAML, manual dispatches work — the scheduler simply never fired).
This tiny Cloudflare Worker presses the same "Run workflow" button every
10 minutes instead. Polling still happens in GitHub Actions; the Worker only
sends one authenticated API call. Free tier is far more than enough
(144 calls/day vs a 100k/day limit). On a public repository Actions minutes
are unmetered, so money is not the cost: the price of the 10-minute cadence is
up to ~10 min of tick wait before a website change is seen, which is the
explicitly chosen trade for 10x fewer dispatches than a per-minute cron.

## One-time setup (needs your GitHub + Cloudflare accounts)

1. **GitHub fine-grained token** (repo-scoped, Actions only):
   GitHub → Settings → Developer settings → Personal access tokens →
   Fine-grained tokens → Generate new token:
   - Resource owner/repo: `samuelpalacioss/ticket-buzz` only
   - Repository permissions: **Actions: Read and write**
   - Expiration: 1 year (rotate by repeating this whole setup with a new token)
   Copy it once — you'll paste it into Cloudflare, never into git or chat.

2. **Create the Worker:** dash.cloudflare.com → Workers & Pages → Create →
   Worker → name it `ticket-buzz-dispatcher` → Deploy (the hello-world).
   Then **Edit code**, delete the starter, paste all of `worker.js`, Deploy.

3. **Add the secrets:** Worker → Settings → Variables and Secrets →
   Add secret: name `GH_TOKEN`, value = the token from step 1.
   Add a second secret: name `NTFY_TOPIC`, value = the same ntfy topic your
   phone subscribes to. It is only used to alert you when a dispatch fails;
   without it the Worker stays log-only.

4. **Add the cron trigger:** Worker → Settings → Triggers → Cron Triggers →
   Add cron expression `*/10 * * * *` (every 10 minutes). Save.

   (Deploying with `npx wrangler deploy` from this folder instead does
   steps 2+4 automatically via `wrangler.toml`; step 3 becomes
   `npx wrangler secret put GH_TOKEN`.)

## Verify

Within ~10 minutes of enabling the cron (the next `*/10` tick — :00, :10, :20 …),
a new run appears in the repo's Actions tab (Event: *workflow_dispatch*,
actor: `samuelpalacioss`).
Worker logs (Workers → ticket-buzz-dispatcher → Logs) show
`ticket-buzz workflow dispatched` or the GitHub error if the token broke.

Dispatch latency measured on this repo: the cron tick → run created is
~25 s, the workflow itself adds ~8 s before the poll step starts, and the poll
of all sources takes ~1.2 s. So a notification is ~35 s after the cron tick —
but the tick itself can be up to 10 min after the page changed, so worst case
is roughly 11 min end to end. Runs cannot overlap: the workflow's
`concurrency` group serializes them and one run takes ~12 s.

## When it breaks

A dead dispatcher is invisible: no run means no log and no notification, which
looks exactly like "no tickets today". So a failed dispatch publishes one ntfy
message to `NTFY_TOPIC` — `ticket-buzz dispatcher FAILED` with the real status
and GitHub body (401 = expired token, 404/422 = renamed workflow).

It is throttled to the `:00` minute of each hour, so a sustained breakage sends
at most 24 messages/day instead of 144 and cannot spend most of ntfy's 250/day
allowance, which would silence the ticket alerts too. Nothing is sent on success.

Tests: `node --test cloudflare/worker.test.mjs` (no network, no deploy).

## Safety notes

- The Worker's HTTP endpoint returns 404 — there is no unauthenticated trigger.
- GitHub's native schedule was removed from `poll.yml` on 2026-12-11 after firing
  0 of the last 100 runs; this dispatcher is the only automatic driver. Manual runs
  overlapping a dispatch are still safe: runs serialize through the workflow's
  `concurrency` group and the shared seen-state means a ticket only buzzes once.
- To stop everything: delete the cron trigger (or the Worker) in Cloudflare,
  and/or disable the workflow in GitHub.
