// ticket-buzz dispatcher: Cloudflare cron -> GitHub workflow_dispatch.
// Exists because GitHub's own scheduler never fired a run for this workflow.
// The actual polling code still runs in GitHub Actions; this only presses
// the "Run workflow" button every 10 minutes. No polling logic lives here.

// NOTE: must match the workflow file path exactly. Renaming the workflow
// (ticket-buzz.yml -> poll.yml) without updating this URL yields GitHub's
// misleading 422 "Workflow does not have 'workflow_dispatch' trigger".
const DISPATCH_URL =
  "https://api.github.com/repos/samuelpalacioss/ticket-buzz/actions/workflows/poll.yml/dispatches";

export default {
  async scheduled(event, env) {
    const res = await fetch(DISPATCH_URL, {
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

    if (!res.ok) {
      const text = await res.text();
      console.error(`ticket-buzz dispatch failed ${res.status}: ${text}`);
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
