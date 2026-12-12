# Manual Grok webhook test

One button, one POST: proves Grok's webhook accepts our events, and measures how
long it takes, **before** any automatic delivery exists. Automatic per-change
delivery stays off until Grok confirms receipt and timing.

The workflow is `.github/workflows/grok-webhook-test.yml`. It is manual only:
`workflow_dispatch` with no inputs, no checkout, `permissions: {}`, one job, one
step, one request.

## What it sends

Exactly one request per run:

- `POST <GROK_WEBHOOK_URL>` over HTTPS; redirects are reported, never followed
- `Content-Type: application/json`
- `Authorization: Bearer <GROK_WEBHOOK_KEY>`
- body: `{"type": "test", "event_id": "github-run-<run_id>", "timestamp": "<UTC ISO-8601>"}`

Any `2xx` is accepted; every other outcome fails the run. `event_id` is derived
from `github.run_id`, so re-running the same run (a retry) reuses the same id and
only a new run produces a new one. The request has a 15 s timeout (configuration
outside 1-30 s is rejected) and the job itself is capped at 5 minutes.

## Setup (you enter the values, never in chat)

1. Store the two repository secrets - Settings -> Secrets and variables ->
   Actions, or from your terminal:

   ```bash
   gh secret set GROK_WEBHOOK_URL   # the full https:// endpoint, query string included
   gh secret set GROK_WEBHOOK_KEY   # the webhook key, without the "Bearer " prefix
   ```

   Confirm the names exist (values are never printed):

   ```bash
   gh secret list -R samuelpalacioss/ticket-buzz
   ```

2. Merge this workflow into the default branch: the "Run workflow" button only
   lists workflows that exist there.
3. Actions -> **grok-webhook-test** -> **Run workflow** (there are no inputs).

## Reading the result

The step prints, and writes the same fields to the run summary:

- `event_id` - quote this back to Grok to confirm receipt and timing
- `http_status` - the response code, or `none` if no response arrived
- `sent_at` / `received_at` - UTC timestamps around the request
- `accepted` - `true` only for a `2xx`

Neither the URL nor the key is ever printed; the URL is treated as a secret too,
because its query string can carry a token.

## When it fails

| Output | Meaning |
| --- | --- |
| `http_status=401` or `403` | Wrong or missing `GROK_WEBHOOK_KEY`. |
| `http_status=404` | Wrong `GROK_WEBHOOK_URL` path. |
| `http_status=301` or `302` | The endpoint redirects; following it is disabled on purpose. |
| `http_status=none` | No response: DNS, TLS, or the 15 s timeout. |
| `GROK_WEBHOOK_URL must be an https:// URL` | The secret is unset or is not `https://`. |
| `GROK_WEBHOOK_KEY is not set` | The secret is unset or empty. |

## Local check

The workflow's exact `run` script is covered by `test_grok_webhook.py`, which
executes it against a throwaway HTTPS server on `127.0.0.1`; no real request is
made:

```bash
python3 -m unittest test_grok_webhook -v
```

## Turning automation on later

Now that this manual proof succeeded, Phase 1 automatic per-change delivery is
implemented in `ticket_buzz.py` and `.github/workflows/poll.yml` using the same
contract (`Authorization: Bearer <key>`, HTTPS only, no redirects, any `2xx`
accepted, `type="ticket_change"`, stable `event_id` reused on retries, trusted
official URLs only, and no raw scraped content in `note`).

Automatic delivery stays **disabled by default** until the repository variable
`GROK_WEBHOOK_ENABLED` is explicitly set to `true` (see the *Automatic Grok
webhook delivery* section in `README.md` for trigger rules, activation, and
rollback). This manual workflow remains unchanged for standalone testing.
