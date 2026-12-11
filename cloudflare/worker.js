// ticket-buzz dispatcher: Cloudflare cron -> GitHub workflow_dispatch.
// Exists because GitHub's own scheduler never fired a run for this workflow.
// The actual polling code still runs in GitHub Actions; this only presses
// the "Run workflow" button every 10 minutes. No polling logic lives here.

// NOTE: must match the workflow file path exactly. Renaming the workflow
// (ticket-buzz.yml -> poll.yml) without updating this URL yields GitHub's
// misleading 422 "Workflow does not have 'workflow_dispatch' trigger".
const DISPATCH_URL =
  "https://api.github.com/repos/samuelpalacioss/ticket-buzz/actions/workflows/poll.yml/dispatches";

// A broken dispatcher is invisible by nature: no run means no log to read and
// no notification, which looks exactly like "no tickets today". So a failed
// dispatch alerts the phone with the real error instead of only the dashboard.
//
// Throttle: only the :00 tick of each hour may alert. A persistent breakage
// (expired token) would otherwise send ~144 alerts/day (one per */10 tick) and
// spend most of ntfy's 250-messages/day allowance, which would silence the
// ticket alerts too. :00 still comes around hourly under a */10 cron, so this
// stays at most 24 alerts/day.
const ALERT_MINUTE = 0;

async function alertFailure(env, event, message) {
  if (!env.NTFY_TOPIC) {
    // No topic configured: stay log-only rather than fail the alert path.
    console.error("no NTFY_TOPIC configured; skipping failure alert");
    return;
  }
  const minutes = new Date(event.scheduledTime).getUTCMinutes();
  if (minutes !== ALERT_MINUTE) return;
  try {
    await fetch(`https://ntfy.sh/${env.NTFY_TOPIC}`, {
      method: "POST",
      headers: {
        Title: "ticket-buzz dispatcher FAILED",
        Priority: "high",
        Tags: "warning",
      },
      body: message,
    });
  } catch (err) {
    console.error(`failure alert could not be published: ${err}`);
  }
}

export default {
  async scheduled(event, env) {
    let res;
    try {
      res = await fetch(DISPATCH_URL, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${env.GH_TOKEN}`,
          Accept: "application/vnd.github+json",
          "X-GitHub-Api-Version": "2022-11-28",
          "User-Agent": "ticket-buzz-dispatcher",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref: "main", inputs: { seed: "false" } }),
      });
    } catch (err) {
      await alertFailure(env, event, `GitHub dispatch unreachable: ${err}`);
      throw err;
    }

    if (!res.ok) {
      const text = await res.text();
      console.error(`ticket-buzz dispatch failed ${res.status}: ${text}`);
      await alertFailure(env, event, `GitHub dispatch failed ${res.status}: ${text.slice(0, 300)}`);
      throw new Error(`GitHub dispatch failed: ${res.status}`);
    }
    console.log("ticket-buzz workflow dispatched");
  },

  // Deliberately no unauthenticated trigger: anyone who found this URL
  // could burn Actions minutes, so HTTP requests get a 404.
  async fetch() {
    return new Response("ticket-buzz dispatcher: cron-triggered only", { status: 404 });
  },
};
