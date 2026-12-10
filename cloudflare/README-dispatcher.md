# External scheduler (Cloudflare cron dispatcher)

Why: GitHub's own `schedule:` trigger produced **zero runs** for this workflow
(active, correct YAML, manual dispatches work — the scheduler simply never fired).
This tiny Cloudflare Worker presses the same "Run workflow" button every
10 minutes instead. Polling still happens in GitHub Actions; the Worker only
sends one authenticated API call. Free tier is far more than enough
(144 calls/day vs a 100k/day limit).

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

3. **Add the secret:** Worker → Settings → Variables and Secrets →
   Add secret: name `GH_TOKEN`, value = the token from step 1.

4. **Add the cron trigger:** Worker → Settings → Triggers → Cron Triggers →
   Add cron expression `3,13,23,33,43,53 * * * *` (UTC; matches Caracas
   local :03/:13/:23/... at UTC-4). Save.

   (Deploying with `npx wrangler deploy` from this folder instead does
   steps 2+4 automatically via `wrangler.toml`; step 3 becomes
   `npx wrangler secret put GH_TOKEN`.)

## Verify

Within 10 minutes of enabling the cron, a new run appears in the repo's
Actions tab (Event: *workflow_dispatch*, actor: `samuelpalacioss`).
Worker logs (Workers → ticket-buzz-dispatcher → Logs) show
`ticket-buzz workflow dispatched` or the GitHub error if the token broke.

## Safety notes

- The Worker's HTTP endpoint returns 404 — there is no unauthenticated trigger.
- If GitHub's native schedule ever starts firing too, both paths are safe:
  runs serialize through the workflow's `concurrency` group and the shared
  seen-state means a ticket still only buzzes once.
- To stop everything: delete the cron trigger (or the Worker) in Cloudflare,
  and/or disable the workflow in GitHub.
