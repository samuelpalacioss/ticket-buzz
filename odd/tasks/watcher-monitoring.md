# Watcher monitoring
Local checks first; deploy only ready components.
## Specs
S1 “Both (recommended)” — “Silent Grok heartbeats, missed-check warnings, repeated website failures and ntfy failure alerts.” Grok: “Detect two missed hourly checks during the 07:01–23:01 Caracas schedule.”
S2 “Warn after three consecutive unexpected source failures or an ntfy publish failure.”
S3 “Local code and tests first (recommended)” — “Prepare the exact Grok prompt and setup steps without changing production.”
S4 “so what should we do now? deploy whats needed if already done”
S5 “go with the best optoin” — persist the live watchdog configuration (KV id, `GROK_WATCHDOG = "on"`, `crons = ["31 * * * *"]`) in the committed `wrangler.toml` so a repository deploy cannot remove missed-check alerts.
## Tasks
T1 S1,S3 worker: relay heartbeat and Telegram watchdog; 141eb69 (421 lines, 17 tests passed, review approved and acknowledged)
T2 S2,S3 worker: website and publish failure monitoring; 1364828 (399 lines, 63 tests passed; review stopped by user)
T3 S4 parent: staged deployment and verification; main pushed, c7ce38d8 deployed with KV; manual heartbeat confirmed; 78beec84 deployed with GROK_WATCHDOG=on, GROK_STATE and cron 31 * * * * via temporary config; preserve these on redeploy
T4 S5 parent: commit the production watchdog config in `cloudflare/grok-relay/wrangler.toml` + `config.test.mjs` guard + README rewrite; 20/20 relay tests pass, `wrangler deploy --dry-run` shows GROK_STATE (035a52820fde4fb1be4654b3c4daed3e) and GROK_WATCHDOG="on"; ed0039b on fix/commit-watchdog-config, pushed, PR #5 open against main; no deploy needed (live 78beec84 already matches)
## Log
L1 What prompt should i send to grok and how to do the other part? Could you do it?
L2 Both (recommended); Local code and tests first (recommended)
L3 so what should we do now? deploy whats needed if already done
L4 continue with no review
L5 Remote KV confirmed 2026-12-12 20:11:10 UTC, misses=0, alerted=false. Heartbeat means routine completion, not individual source health. 17 relay tests passed.
L6 go with the best optoin
L7 Policy while writing T4: no secret values in the repo; the KV namespace id is not a credential and is required for a safe repository deploy; deploying itself stays a user decision.
L8 commit + pr
