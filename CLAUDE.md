# HireOps Voice — Claude Code project memory

## Documents and precedence
- `docs/SPEC.md` — product source of truth (scope, flows, data model, phases, acceptance criteria)
- `CLAUDE.md` (this file) — engineering rules
- `docs/PROMPTS.md` — execution instructions per phase
- `docs/DECISIONS.md` — decision log; append an entry for every non-trivial choice
Precedence: SPEC.md > CLAUDE.md > PROMPTS.md. If they disagree, stop and flag it. Never resolve silently.

## What this project is
An AI recruiting agent for a recruitment agency: resume intake and parsing, evidence-based scoring,
recruiter approval in Slack, voice screening calls, scorecards written to the ATS via MCP, and
interview booking with WhatsApp confirmation. Built in three shippable slices (see SPEC §5).

## Stack
- Python 3.12 with `uv`. FastAPI, Pydantic v2, SQLAlchemy 2.0 async, Alembic
- Postgres 16 + pgvector — system of record, vectors, LangGraph checkpoints
- RabbitMQ (aio-pika) — background jobs only
- Redis — caching, rate limiting, temporary state, locks
- LangGraph — agent, `interrupt()` for approvals, Postgres checkpointer
- LLM: Anthropic primary, OpenAI alternative. Embeddings: OpenAI `text-embedding-3-small` (1536 dims).
  Development: Gemini free tier (`gemini-3.5-flash-lite`, `gemini-embedding-001` at 1536 dims),
  synthetic data only; refused when `ENVIRONMENT=production`
- Langfuse Cloud for tracing (configurable; not in Docker Compose)
- MCP: official `mcp` Python SDK 2.x, `MCPServer` (the 2.x name of FastMCP; `mcp.server.fastmcp` is gone)
- Voice: Pipecat; telephony Exotel first, Twilio possible later
- Slack (Bolt), Google Calendar, WhatsApp Cloud API
- Next.js (App Router) + TypeScript + Tailwind in `web/`
- Docker Compose locally; AWS EC2 + S3 for deploy; GitHub Actions CI

## Repo layout (target — create directories only in the phase that needs them)
```
backend/src/hireops/  api/ core/ db/ agent/ workers/ integrations/ mcp_ats/ voice/
backend/tests/
evals/                datasets, runners, results/
web/                  Next.js dashboard
infra/                docker-compose.yml, Dockerfiles
docs/                 SPEC.md, DECISIONS.md, PROMPTS.md, REPORT.md
```

## Commands
### Implemented
Run from the repo root. First time: `cp .env.example .env`, then set `JWT_SECRET` (at least 32
characters: `python -c "import secrets; print(secrets.token_urlsafe(48))"`) and keep
`AUTH_COOKIE_SECURE=false` for http://localhost; the API refuses to start without `JWT_SECRET`.
- `docker compose -f infra/docker-compose.yml up -d --wait` (Postgres+pgvector, Redis, RabbitMQ; waits for healthy)
- `uv run --project backend alembic -c backend/alembic.ini upgrade head` (and `downgrade base`)
- `uv run --project backend pytest backend/tests` (needs the compose services; uses a `<db>_test` database
  and Redis database 15, flushed per API test; `test_approval_restart.py` starts and SIGKILLs real API
  and worker processes)
- `uv run --project backend ruff check .` and `uv run --project backend ruff format --check .`
- `uv run --project backend pre-commit run --all-files` (install hooks once: `... pre-commit install`)
- `uv run --project backend fastapi dev backend/src/hireops/api/main.py` (public: `GET /health`,
  `POST /auth/login`, the Slack callback `POST /slack/events`. Recruiter or admin session:
  `GET /auth/me`, `POST /auth/logout`, `POST /auth/mcp-token`, `POST /jobs`, `POST /jobs/{job_id}/applications` with a
  multipart PDF `file`, `POST /jobs/{job_id}/shortlist?k=5`. Admin only: `POST /users`,
  `GET /users`, `PATCH /users/{user_id}`. Slack setup: `docs/SLACK_SETUP.md`, then `ngrok http 8000`)
- Login flow (Phase 4): `POST /auth/login` with `{"email", "password"}` sets the httpOnly
  `hireops_session` cookie (8 hours) and the readable `hireops_csrf` cookie; every POST/PATCH/DELETE
  must send the `hireops_csrf` value in `X-CSRF-Token`. 5 failed logins per email in 15 minutes give
  429. curl example with a cookie jar in `docs/SLACK_SETUP.md` (section 6)
- `uv run --project backend python -m hireops.cli.users create --email <email> --role admin
  [--slack-user-id U…]` (creates a user, e.g. the first admin; password at a hidden prompt, twice;
  a linked Slack member id makes the user a Slack approver)
- `uv run --project backend python -m hireops.cli.users set-password --email <email>` (new password at
  a hidden prompt, twice; audit entry `user.password_reset`; clears that email's login lockout)
- `uv run --project backend python -m hireops.workers.application_score` (the `application.score`
  worker: scores each parsed application; the `resume.parse` worker queues them)
- `uv run --project backend python -m hireops.workers.approval_resume` (the `approval.resume`
  worker: resumes screening_pipeline threads after a Slack decision, and `ats_write` threads, which
  need the MCP server running; catches up on startup)
- `uv run --project backend python backend/scripts/generate_synthetic_data.py --out data --seed 42`
  (30 resumes, 5 JDs, 4 bad files and `manifest.json` into git-ignored `data/`; deterministic)
- `uv run --project backend python -m hireops.workers.resume_parse` (the `resume.parse` worker; needs
  the provider keys in `.env`: `GEMINI_API_KEY` in development; stops cleanly on Ctrl-C/SIGTERM)
- `uv run --project backend python backend/scripts/run_parse_batch.py --email <recruiter> --first 1 --last 30`
  (logs in, password from `HIREOPS_PASSWORD` or a hidden prompt; uploads generated resumes to the
  running API and waits for the worker; state in `data/parse_batch.json`)
- `uv run --project backend python backend/scripts/parse_accuracy_report.py --worker-log worker.log`
  (Markdown report: outcomes, cost, latency, per-field accuracy vs manifest, hallucination check)
- `uv run --project backend pytest -c backend/pyproject.toml evals/tests` (deterministic evals:
  no network, no keys; replays the committed fixtures in `evals/fixtures/scoring/`)
- `uv run --project backend python -m evals.label` (label pairs 1-5 yourself; `--relabel <pair_id>`)
- `uv run --project backend python -m evals.run --suite scoring` (live Gemini free-tier eval of the
  labeled pairs; `--record` saves fixtures; `--replay` prints the report from fixtures; writes
  `evals/results/<date>-scoring-<model>.md/.json`; progress in `data/eval_scoring_state.json`)
- `uv run --project backend python -m hireops.mcp_ats` (MCP ATS server, Phase 5: Streamable HTTP at
  `http://127.0.0.1:8001/mcp`; needs `JWT_SECRET` and `MCP_AGENT_SECRET` in `.env`. Bearer token for a
  recruiter: `POST /auth/mcp-token` with session cookie + `X-CSRF-Token`; valid 60 minutes, for the MCP
  server only. Every write tool needs an approved `ats_write` approval for that exact call)
- `uv run --project backend python -m hireops.cli.ats propose --application <id> --tool add_note|add_scorecard|update_stage --args <file.json>`
  (development only, refused in production: proposes one ATS write, posts it to Slack; after a
  recruiter approves, the `approval.resume` worker runs it through the MCP server. `repost
  --approval <id>` re-sends a proposal whose Slack post failed. Full manual run with MCP Inspector:
  `docs/MCP_SETUP.md`)
- MCP Inspector (Node 22.23.4+): `npx -y @modelcontextprotocol/inspector@2.21.0 --cli http://127.0.0.1:8001/mcp
  --transport http --header "Authorization: Bearer $MCP_TOKEN" --method tools/list` (token from
  `POST /auth/mcp-token`; without one the Inspector attempts OAuth and stops)
- `docker run --rm -v "$PWD":/repo:ro zricethezav/gitleaks:latest git /repo --log-opts="--all"`
  (secret scan of all history; `.gitleaks.toml` allowlists only fixture cache keys; expect no leaks)

### Planned (do not assume these work until moved to Implemented)
- `cd web && npm run dev`

## Engineering rules
- Work one phase / one feature at a time. Plan first; wait for approval before large changes.
- Before using any third-party SDK API (Pipecat, LangGraph, MCP, Langfuse, Exotel, Slack, Google, WhatsApp),
  check the current official documentation. These libraries change quickly.
- Tests with every feature. Run ruff and pytest before saying "done".
- Migrations: one per phase, reversible where practical, and tested (upgrade + downgrade).
- Every LLM output that feeds code is a Pydantic model (structured output). No string parsing.
- Every LLM and embedding call goes through `core/llm.py` (traced, cost and latency logged).
- **Approvals:** every external side effect (outbound call, ATS write, calendar booking, WhatsApp,
  any external communication) requires explicit recruiter approval. No auto-approve in production code.
  Approval may be mocked only inside automated tests.
- **Consent:** call recording is off by default and enabled only after recorded candidate consent.
- Secrets only from environment via `core/config.py`. Never hardcode or commit secrets.
- Never read, print, grep or scan the contents of `.env` or any other secrets file. Check such files
  by name only (exists, git-ignored, untracked). Run secret scanners and other content tools with
  `.env` excluded.
- Only synthetic candidate data in `data/` and `evals/`. Never commit real resumes or recordings.
- Provider interfaces only where agreed: LLM, embeddings, telephony. No other speculative abstractions.
- Keep it an MVP: do not add features outside SPEC.md. If something seems missing, flag it.
- After each feature, add a `docs/DECISIONS.md` entry (what, why, alternatives, trade-off).
