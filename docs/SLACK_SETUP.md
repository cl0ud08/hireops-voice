# Slack approvals: local setup

Phase 3 posts each shortlist to a Slack channel, where a recruiter approves or rejects a screening
call per candidate. Since Phase 4 only active HireOps users whose Slack member id is linked to
their account can decide, and the shortlist endpoint needs a logged-in recruiter or admin. Slack must reach `POST /slack/events` on your laptop, so local development
uses a tunnel. Only synthetic candidate data goes to Slack in development.

Checked against the official docs on 2026-12-16 (Slack app manifest and interactivity references,
ngrok free plan, Cloudflare quick tunnels).

## 1. Tunnel (ngrok)

ngrok's free plan includes one development domain that stays the same across restarts, so
Slack's request URL is set once. (A Cloudflare quick tunnel needs no account, but its URL changes
on every run and Slack's request URL would need editing each time.)

```
brew install ngrok
# sign up at https://dashboard.ngrok.com, copy your authtoken
ngrok config add-authtoken <token>
ngrok http 8000
```

`ngrok http 8000` uses your dev domain automatically (shown in the dashboard and in ngrok's output,
for example `https://<name>.ngrok-free.dev`). ngrok's browser warning page only appears on browser
GET requests; Slack's POSTs are not affected. Free plan: 20,000 requests a month.

## 2. Workspace and channel

1. Create a workspace at https://slack.com/get-started#/createnew (for example `hireops-dev`).
2. Create a channel `#hireops-approvals`.

## 3. App (from a manifest)

1. Open https://api.slack.com/apps?new_app=1 → **From a manifest** → pick the workspace.
2. Paste this manifest, with your ngrok domain, then **Create**:

```yaml
display_information:
  name: HireOps Approvals
features:
  bot_user:
    display_name: HireOps
    always_online: false
oauth_config:
  scopes:
    bot:
      - chat:write
settings:
  interactivity:
    is_enabled: true
    request_url: https://<your-domain>/slack/events
  org_deploy_enabled: false
  socket_mode_enabled: false
  token_rotation_enabled: false
```

- `chat:write` is the only scope: it covers posting the shortlist (`chat.postMessage`), updating it
  after each decision (`chat.update`) and private notes to the clicker (`chat.postEphemeral`).
- Only Interactivity is used (no event subscriptions), so Slack sends no verification challenge
  when you save; the API need not be running then.
- Socket Mode is off on purpose: SPEC §4 requires requests verified with the signing secret.

3. **Install App → Install to Workspace → Allow.**
4. In `#hireops-approvals`: `/invite @HireOps` (the bot can post only in channels it belongs to).

## 4. `.env`

Fill these yourself; never commit them or paste them anywhere.

```
SLACK_BOT_TOKEN=            # xoxb-…  Install App → Bot User OAuth Token
SLACK_SIGNING_SECRET=       # Basic Information → App Credentials → Signing Secret
SLACK_APPROVALS_CHANNEL_ID= # C…  channel details, at the bottom
JWT_SECRET=                 # API sessions (Phase 4), at least 32 characters:
                            #   python -c "import secrets; print(secrets.token_urlsafe(48))"
AUTH_COOKIE_SECURE=false    # http://localhost only; true (the default) everywhere else
```

Leave `SLACK_API_BASE_URL` unset (tests point it at a fake Slack server). Check without printing
any secret (expect `True True`):

```
uv run --project backend python -c "from hireops.core.config import get_settings as g; s=g(); print(s.slack_configured, s.jwt_secret is not None)"
```

Without these, the shortlist endpoint and `/slack/events` answer 503; with
`ENVIRONMENT=production` the app refuses to start.

## 5. Your HireOps account, linked to Slack

Approvers are HireOps users with their Slack member id linked (Slack: profile → ⋮ → Copy
member ID). Create the first admin with the CLI; it asks for the password twice at a hidden
prompt (12 to 128 characters):

```
uv run --project backend python -m hireops.cli.users create --email you@agency.in --role admin --slack-user-id U…
```

An admin adds recruiters with `POST /users` and links, unlinks, promotes or deactivates them
with `PATCH /users/{id}` (`{"slack_user_id": "U…"}`, `{"role": "admin"}`, `{"is_active": false}`).

## 6. Run

From the repo root, with `docker compose -f infra/docker-compose.yml up -d --wait` done and the
database migrated (`uv run --project backend alembic -c backend/alembic.ini upgrade head`):

| Terminal | Command |
|---|---|
| 1 | `uv run --project backend fastapi dev backend/src/hireops/api/main.py` |
| 2 | `uv run --project backend python -m hireops.workers.approval_resume` |
| 3 | `ngrok http 8000` |

Check the tunnel: `curl -s https://<your-domain>/health` → 200.

Log in (the session cookie goes to `data/.cookies`, which git ignores), then post a shortlist
for a job with scored applications. State-changing requests must send the `hireops_csrf`
cookie's value in `X-CSRF-Token`:

```
read -r -p "Email: " HIREOPS_EMAIL; read -rs -p "Password: " HIREOPS_PASSWORD; echo
printf '{"email":"%s","password":"%s"}' "$HIREOPS_EMAIL" "$HIREOPS_PASSWORD" |
  curl -s -c data/.cookies -H 'content-type: application/json' -d @- localhost:8000/auth/login
CSRF=$(awk '$6 == "hireops_csrf" {print $7}' data/.cookies)

curl -s -b data/.cookies -H "X-CSRF-Token: $CSRF" -X POST "http://localhost:8000/jobs/<job_id>/shortlist?k=5"
```

(The `printf` line assumes the password has no `"` or `\`.) Sessions last 8 hours; log out
with `curl -s -b data/.cookies -H "X-CSRF-Token: $CSRF" -X POST localhost:8000/auth/logout`.

One message appears in the channel, one section per candidate with **Approve call** (green, with
a confirmation dialog) and **Reject** (red). Each click is replaced by "✅ Call approved by @you" or
"❌ Rejected by @you"; the worker logs `resumed=True`. Calling the endpoint again posts nothing new
(a larger `k` adds candidates).

Restart check by hand: with one candidate still waiting, kill both processes
(`pkill -9 -f "fastapi dev backend/src/hireops/api/main.py"; pkill -9 -f "hireops.workers.approval_resume"`),
start them again and click. A click made while the worker is down is applied when it starts
(the decision is saved by the API; the worker's startup catch-up and the queued message resume
it, the second one as a no-op).

## Troubleshooting

| Symptom | Cause |
|---|---|
| Shortlist returns 502 | Slack refused the post (logged with Slack's error code): bot not in the channel (`not_in_channel`), wrong channel id, or bad token. Approvals are saved; call again to re-post. |
| Shortlist returns 503 | Slack settings missing in `.env`, or the API was started before they were added: restart it. |
| Shortlist returns 409 | Another shortlist for the same job is being posted (Redis lock, 60 s). |
| Clicking shows an error triangle in Slack | Slack could not reach the request URL: ngrok not running, wrong domain in the manifest, or the API is down. |
| ngrok shows `POST /slack/events 401` | Signature check failed: wrong `SLACK_SIGNING_SECRET`, or the laptop clock is more than 5 minutes off. |
| "You are not allowed to approve or reject calls." | Your Slack member id is not linked to an active HireOps user (`GET /users` as an admin shows the links). |
| Shortlist returns 401 / 403 | Not logged in or the session expired (8 hours): log in again. 403: the `X-CSRF-Token` header is missing or doesn't match the cookie. |
| Login returns 429 | 5 failed logins for that email within 15 minutes; wait for `Retry-After` seconds. |
| Buttons change but the stage stays `awaiting_call_approval` | The worker is not running; start it (its catch-up applies the decision). |
