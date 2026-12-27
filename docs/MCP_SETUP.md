# MCP ATS server: run it, test it with MCP Inspector, approve writes in Slack

The MCP ATS server (Phase 5) exposes the HireOps database to MCP clients with five tools:
`list_jobs`, `get_application` (reads), and `update_stage`, `add_scorecard`, `add_note` (writes).
Every write needs an `ats_write` approval that a linked recruiter approved in Slack for exactly
that call; the server refuses anything else. Run every command from the repo root.

## 1. Prerequisites

- Phase 3/4 setup done: Slack app installed (`docs/SLACK_SETUP.md`), your admin user linked to
  your Slack member id, `JWT_SECRET` in `.env`.
- `MCP_AGENT_SECRET` in `.env`: at least 32 characters, different from `JWT_SECRET`:
  `python -c "import secrets; print(secrets.token_urlsafe(48))"`. The other `MCP_*` defaults
  (`.env.example`) work locally.
- Node.js 22.23.4+ (for MCP Inspector; checked with Inspector 2.21.0).
- Services up and the database migrated:

```
docker compose -f infra/docker-compose.yml up -d --wait
uv run --project backend alembic -c backend/alembic.ini upgrade head
```

## 2. Start the processes

| Terminal | Command |
|---|---|
| 1 | `uv run --project backend fastapi dev backend/src/hireops/api/main.py` |
| 2 | `uv run --project backend python -m hireops.mcp_ats` |
| 3 | `uv run --project backend python -m hireops.workers.approval_resume` |
| 4 | `ngrok http 8000` (Slack clicks reach `POST /slack/events` through it) |

Terminal 2 listens on `http://127.0.0.1:8001/mcp`. A request without a token gets 401.

## 3. Get an MCP token (terminal 5)

Log in with the cookie jar (password at a hidden prompt), then ask for a token for the MCP
server. It is valid for 60 minutes and only for the MCP server; keep it in this shell only.

```
read -r -p "Email: " HIREOPS_EMAIL; read -rs -p "Password: " HIREOPS_PASSWORD; echo
printf '{"email":"%s","password":"%s"}' "$HIREOPS_EMAIL" "$HIREOPS_PASSWORD" |
  curl -s -c data/.cookies -H 'content-type: application/json' -d @- -o /dev/null -w 'login %{http_code}\n' localhost:8000/auth/login
unset HIREOPS_PASSWORD
CSRF=$(awk '$6 == "hireops_csrf" {print $7}' data/.cookies)
MCP_TOKEN=$(curl -s -b data/.cookies -H "X-CSRF-Token: $CSRF" -X POST localhost:8000/auth/mcp-token |
  python3 -c 'import sys, json; print(json.load(sys.stdin)["access_token"])')
echo "token: ${#MCP_TOKEN} characters"
```

(The `printf` line assumes the password has no `"` or `\`.) The token is passed to the Inspector
on its command line, so it is visible in your process list while the Inspector runs; that is
acceptable on your own machine. Don't save it in the Inspector's server catalog: headers there
are stored as plain text (`~/.mcp-inspector/mcp.json`).

A short alias for the Inspector CLI in this shell:

```
inspect() { npx -y @modelcontextprotocol/inspector@2.21.0 --cli http://127.0.0.1:8001/mcp --transport http --header "Authorization: Bearer $MCP_TOKEN" "$@"; }
```

## 4. Reads

```
inspect --method tools/list
inspect --method tools/call --tool-name list_jobs --tool-arg limit=5
```

Pick an application that has had its call approved (Phase 3):

```
docker compose -f infra/docker-compose.yml exec postgres psql -U hireops -d hireops -c \
  "SELECT a.id, c.name, a.stage FROM applications a JOIN candidates c ON c.id = a.candidate_id WHERE a.stage = 'call_approved'"
APP=<an id from that list>
inspect --method tools/call --tool-name get_application --tool-arg application_id=$APP
```

`get_application` shows stage, score and evidence, scorecard, notes and approvals; never the
candidate's email, phone or resume text.

## 5. A write without approval is refused

```
inspect --method tools/call --tool-name add_note --tool-arg application_id=$APP \
  --tool-arg body="Inspector test" --tool-arg approval_id=00000000-0000-4000-8000-000000000000
```

Expected: `isError: true`, text `... approval_not_found: no such approval`. Nothing is written;
the refusal is audited as `ats.write_refused`.

## 6. Propose, approve in Slack, and let the agent write

Propose a note (development-only CLI; refused when `ENVIRONMENT=production`):

```
echo '{"body": "Phase 5 manual test: strong SQL, prefers Bengaluru."}' > data/note.json
uv run --project backend python -m hireops.cli.ats propose --application $APP --tool add_note --args data/note.json
```

A message "ATS write: Add note" appears in the approvals channel with the full note. Click
**Approve write** (and confirm). Terminal 3 logs `action=ats_write ... resumed=True`; the agent
calls `add_note` on the MCP server with the approval id. Check:

```
inspect --method tools/call --tool-name get_application --tool-arg application_id=$APP
```

The note is there (`created_by: agent:screening_pipeline`) and the approval shows
`executed: true`.

The same approval can't be used for anything else, and repeating the same call writes nothing:

```
NOTE_APPROVAL=<approval_id of the add_note approval from get_application>
inspect --method tools/call --tool-name add_note --tool-arg application_id=$APP \
  --tool-arg body="Phase 5 manual test: strong SQL, prefers Bengaluru." --tool-arg approval_id=$NOTE_APPROVAL
inspect --method tools/call --tool-name add_note --tool-arg application_id=$APP \
  --tool-arg body="Something else" --tool-arg approval_id=$NOTE_APPROVAL
```

Expected: the first returns the same `note_id` as before (no second note); the second is refused
with `arguments_differ`.

Then a scorecard (moves the application to `screened`), approved:

```
cat > data/scorecard.json <<'JSON'
{"scorecard": {"items": [
  {"criterion": "Python experience", "rating": 4, "evidence": "Built Django APIs for 3 years"},
  {"criterion": "Notice period", "rating": 3, "evidence": "Two months"}],
  "overall": 3.5, "recommendation": "advance"}}
JSON
uv run --project backend python -m hireops.cli.ats propose --application $APP --tool add_scorecard --args data/scorecard.json
```

Click **Approve write**. `get_application` shows the scorecard and stage `screened`.

And a stage change, rejected:

```
echo '{"to_stage": "not_selected"}' > data/stage.json
uv run --project backend python -m hireops.cli.ats propose --application $APP --tool update_stage --args data/stage.json
```

Click **Reject**. The stage stays `screened`; the audit log has `ats_write.finished` with
`outcome: rejected` and no `ats.update_stage` entry.

## 7. The audit trail

```
docker compose -f infra/docker-compose.yml exec postgres psql -U hireops -d hireops -c \
  "SELECT created_at, actor, action, payload->>'tool' AS tool, payload->>'outcome' AS outcome, payload->>'reason' AS reason FROM audit_log WHERE action LIKE 'ats%' OR action LIKE 'approval.%' OR action = 'auth.mcp_token_issued' ORDER BY id DESC LIMIT 20"
```

## 8. The Inspector web UI

```
npx -y @modelcontextprotocol/inspector@2.21.0 --server-url http://127.0.0.1:8001/mcp --transport http --header "Authorization: Bearer $MCP_TOKEN"
```

It prints a local URL with a one-time token and opens the browser. Connect, open **Tools**, and
run `list_jobs` or `get_application`; a write without an approved approval shows the same
refusal as above. Don't save the server to the catalog (the header would be stored in plain
text).

## Troubleshooting

| Symptom | Cause |
|---|---|
| Inspector: `auth_required ... Interactive OAuth requires a TTY` | No `Authorization` header (empty `$MCP_TOKEN`, or the token expired after 60 minutes): get a new token (section 3). The server has no OAuth login, so without a token the Inspector can't connect. |
| HTTP 401 from `/mcp` | Missing, expired or wrong token; a Phase 4 session cookie value is not an MCP token; the user was deactivated. |
| HTTP 421 from `/mcp` | The Host header isn't in `MCP_ALLOWED_HOSTS` (use `127.0.0.1:8001` or `localhost:8001`, or change both `MCP_RESOURCE_URL` and `MCP_ALLOWED_HOSTS`). |
| The MCP server exits at start with `MCP_AGENT_SECRET is not set` / `must differ from JWT_SECRET` | Fix `.env` (section 1). |
| Approved, but nothing written; terminal 3 logs `AtsUnavailable` | The MCP server (terminal 2) isn't running. Start it; the write is retried, and the worker's startup catch-up applies it at the latest on its next start. |
| `ats_write.finished` with `outcome: refused` | The server refused the approved write (e.g. `invalid_stage`: the application moved on, or `scorecard_exists`). Nothing was written; propose again if still wanted. |
| `propose`: `already has a pending ATS write` | One pending write per application: approve or reject the earlier message first. |
| `propose`: Slack refused the post | The approval is saved; fix Slack, then `python -m hireops.cli.ats repost --approval <id>` (the id is in the error). |
