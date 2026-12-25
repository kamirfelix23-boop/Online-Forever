<div id="Phantom" align="center">
    <h1>Online Forever</h1>
    <p>Keep your Discord account online 24/7 — controlled from your DMs.</p>
</div>

---

## What this is

A single Discord user account (selfbot) that holds a persistent gateway session, exposes a presence and custom status, and accepts control commands through direct messages. It is designed to run on [Render](https://render.com) as a Web Service kept alive by [cron-job.org](https://cron-job.org), so your PC can be off.

## Features

- **Resilient gateway**: RESUME support (`session_id` + `resume_gateway_url`), sequence tracking, heartbeat ACK monitoring with forced reconnect on stale sockets, jittered exponential backoff, and fatal close-code handling (4004/4010/4011/4012/4013/4014 stop the process so Render reports the failure).
- **Reliable presence**: all presence updates are serialized through one sender that stays inside Discord's op 3 window; state is applied explicitly on READY, re-applied after every RESUME (op 6), and refreshed every 60 seconds so the custom status survives other sessions touching the account's presence.
- **Owner lock**: set `OWNER_ID` and only that account can control the bot.
- **Persistent state**: status mode and custom text survive restarts in `data/state.json` (override with `STATE_FILE`).
- **Honest health checks**: `/healthz` returns `200` only when the gateway is READY and heartbeats are fresh, `503` otherwise. `/status` returns full JSON, `/` a human page.
- **Better commands**: case/emoji-preserving custom status text, 128-char validation, aliases (`text`, `estado`, `clear`), diagnostics (`diag`/`health`), manual reconnect (`reconnect` RESUME / `reset` fresh IDENTIFY), `ping`, `uptime`, `help`, and both original prefixes (`rezty ` / `rezy `).
- **No hidden crashes**: invalid tokens exit with code `1`; corrupt state files fall back to env defaults; REST calls use bounded retries (3 attempts) for 429/5xx and transport errors, honour Discord's `retry_after` (clamped to 60 s), and recreate stale DM channels once on 404.

## Environment variables

| Variable | Required | Default | Notes |
|---|---|---|---|
| `DISCORD_TOKEN` | yes | — | Your account token. Rejected token (401) stops the process. |
| `OWNER_ID` | recommended | — | Your numeric Discord user ID. Without it, anyone who DMs the account can control it. |
| `STATUS_MODE` | no | `online` | `online`, `idle`, `dnd`, `invisible` (alias `offline`). |
| `STATUS_TEXT` | no | `Online 24/7` | Custom status text, capped at 128 characters. |
| `PORT` | no | `8080` | Render sets this automatically. |
| `STATE_FILE` | no | `data/state.json` | Where desired state is persisted. |

## Commands (via DM to the account)

Prefix `rezty ` or `rezy `. Keywords are case-insensitive; custom status text keeps its original case and emoji.

| Command | Action |
|---|---|
| `rezty on` / `rezty online` | Online |
| `rezty idle` / `rezty ausente` | Idle |
| `rezty dnd` | Do Not Disturb |
| `rezty offline` / `rezty invisible` | Invisible |
| `rezty status: some text` / `rezty text some text` | Set custom status text (max 128) |
| `rezty status clear` / `rezty clear` | Remove custom status text |
| `rezty status` / `rezty estado` | Show current mode and text |
| `rezty ping` | Measure Discord API latency |
| `rezty uptime` | Process uptime, connection time, session/resume counts |
| `rezty diag` / `rezty health` | Full diagnostics: gateway state, ACK age, sessions, presence |
| `rezty reconnect` | Close the socket and reconnect, resuming the session (RESUME) |
| `rezty reset` | Drop the saved session and reconnect with a fresh IDENTIFY |
| `rezty help` | Full command list |

## HTTP endpoints

- `GET /healthz` — `200` JSON when online and heartbeats fresh, `503` otherwise. Point cron-job.org here.
- `GET /status` — always `200`, full JSON snapshot (ready, fresh, user_id, status, text, uptime, sessions, resumes, heartbeat_interval, heartbeat_ack_age_seconds, last_heartbeat_ack_at, last_command_at, fatal_error).
- `GET /` — plain text human summary.

## Deploy on Render

`render.yaml` is a blueprint for a free Web Service. Push the repo, then in Render: **New → Blueprint** and select the repository. Fill the `DISCORD_TOKEN` (and `OWNER_ID`) secrets in the dashboard. Do **not** create the old Worker service; a worker does not expose HTTP and cannot be pinged. Delete any existing `discord-selfbot` Worker + cron-job before switching.

> Free Web Services sleep after ~15 minutes without inbound traffic and have a monthly instance-hour cap. A cron-job.org ping every 5 minutes keeps it awake.

## Setup with cron-job.org

1. After Render deploys, open `https://<your-service>.onrender.com/healthz`. It should return `200` JSON with `"ready": true`.
2. On cron-job.org create a job:
   - **URL**: `https://<your-service>.onrender.com/healthz`
   - **Schedule**: every 5 minutes
   - **Request method**: GET
3. In the job's **Notifications**, enable failure alerts and/or a webhook. To auto-recover from a stuck process, set **Success response must contain**: `"ok":true` — a `503` then counts as failure. If you want Render to redeploy on failure, use a **Deploy Hook** URL in the notification webhook.
4. Point monitoring at `/healthz`, not `/` — `/` always returns `200` and will hide a dead gateway.

## Local run

```bash
pip install -r requirements.txt
set DISCORD_TOKEN=...   # PowerShell: $env:DISCORD_TOKEN="..."
set OWNER_ID=...
python main.py
```

Health endpoints are on `http://localhost:8080`.

## Tests

```bash
python -m unittest discover -s tests
```

62 tests cover config validation, command parsing (including the `text`/`estado`/`clear`/`diag`/`reconnect`/`reset` aliases), diagnostics formatting, state persistence, REST retry and DM recovery paths, HTTP health endpoints, identify/resume/re-identify flow, presence updates, periodic presence refresh and teardown, never-expiring custom status persistence via settings-proto (protobuf merge preserving unrelated sections and fields), heartbeat timeout, owner filtering, malformed gateway frames, and fatal close handling.

## Project layout

```
main.py        entrypoint: logging, health server, shutdown
config.py      env parsing and limits
commands.py    pure command parser, validation, reply formatting
state.py       atomic JSON persistence for presence state
gateway.py     Discord gateway supervisor, presence sender, DM dispatcher, REST
health.py      HealthState and threaded HTTP server
tests/         unit and gateway tests with a fake WebSocket server
```

## Disclaimer

By using this code, you are automating your Discord Account. This is against Discord's Terms of Service and Community Guidelines. If not used properly, your account(s) might get suspended or terminated by Discord. The author is not responsible for any consequences that may arise from the use of this code. Use at your own risk.

This repository is in no way affiliated with, authorized, maintained, sponsored, or endorsed by Discord Inc.
