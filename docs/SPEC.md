# HireOps Voice — Product & Technical Spec

> **Document precedence:** SPEC.md (product source of truth) > CLAUDE.md (engineering rules) >
> PROMPTS.md (execution instructions). If they disagree, flag the contradiction — never resolve it silently.

## 1. Problem
Recruitment agencies spend most of a recruiter's day on resume screening and first-round phone
screens. HireOps automates the pipeline end to end while a recruiter explicitly approves every
external action.

**Success metrics (measured in eval reports, README and REPORT):**
- Screening agreement with human labels: precision@5 on 100 labeled resume–JD pairs
- Time per candidate: manual baseline vs HireOps
- Voice: p50/p95 turn latency (end of user speech → first audio byte) and interruption (barge-in) handling success rate
- Cost per candidate (LLM + embeddings + STT + TTS + telephony)

## 2. User flow
1. Recruiter (authenticated) creates a Job: title, JD text, must-haves, nice-to-haves, screening questions.
2. Applications arrive (upload endpoint) → queued.
3. Worker parses resume PDF → structured `CandidateProfile` (LLM structured output) + embedding.
4. Scoring agent scores each requirement with verbatim evidence quotes → overall score + rationale.
5. Shortlist posted to Slack → **recruiter approves the outbound screening call**.
6. Voice screening call (Exotel). Recording is **off by default**; enabled only after the candidate gives
   explicit consent, which is stored with timestamp and audit entry. Candidate can ask for a human.
7. Transcript → `Scorecard` → **recruiter approves** → scorecard written to ATS via MCP.
8. Agent proposes interview slots → **recruiter approves booking** → Google Calendar event created →
   **recruiter approves message** → WhatsApp confirmation sent.
9. Dashboard (authenticated) shows pipeline, candidate detail, transcript, scorecard, metrics.

**Rule:** every external side effect — outbound calls, ATS writes, calendar bookings, WhatsApp
messages, any external communication — requires explicit recruiter approval. There is no production
auto-approve. Mocked approvals are allowed only in automated tests.

## 3. Data model (Postgres)
Tables are created **in the phase that first needs them**, via reversible, tested Alembic migrations.
Phase 0 creates no domain tables.

Tenant-ready: domain tables carry `agency_id`. The MVP runs a single agency; multi-agency onboarding,
subscriptions and billing are out of scope.

- `agencies` (id, name, created_at)
- `users` (id, agency_id, email, password_hash, role, is_active, slack_user_id, created_at)
  - `email` stored lowercased and unique; `role` is `admin` | `recruiter` (check constraint)
  - `slack_user_id` (amended 2026-12-18): the user's Slack member id, unique when set; only active
    users with a linked id can decide approvals in Slack
- `jobs` (id, agency_id, title, jd_text, must_haves jsonb, nice_to_haves jsonb, screening_questions jsonb, requirements jsonb, requirements_model, created_by, created_at)
  - `requirements` is the scoring agent's requirement list (must/nice), extracted once per job and reused for every application, so all candidates for a job are scored against the same list
- `candidates` (id, agency_id, name, email, phone, resume_url, resume_text, profile jsonb, embedding vector(1536), embedding_model, created_at)
  - `resume_text` is the text extracted from the resume; Phase 2 validates evidence quotes against it
- `applications` (id, agency_id, job_id, candidate_id, stage, score float, rationale jsonb, created_at, updated_at)
  - `stage` stored as text with a check constraint (easier to evolve than a Postgres enum).
    Phase 1–2 stages: `received`, `parsed`, `parse_failed`, `scored`, `score_failed`.
    Phase 3 stages: `awaiting_call_approval`, `call_approved`, `call_rejected`.
    Phase 5 stages (amended 2026-12-27): `screened` (scorecard written; `add_scorecard` moves
    `call_approved` → `screened`) and `not_selected` (recruiter's final no, via `update_stage`
    from `call_approved` or `screened` only)
  - `rationale` holds per-requirement verdicts with validated verbatim evidence quotes
- `approvals` (id, agency_id, application_id, action, status, requested_at, decided_by, decided_at, slack_channel, slack_ts)
  - `action` and `status` are text with check constraints: action `call` (Phase 3), `ats_write`
    (Phase 5; later phases add `booking`, `message`), status `pending` | `approved` | `rejected`
  - `payload`, `executed_at`, `result` (amended 2026-12-27): an `ats_write` approval authorizes
    exactly one MCP write tool call; `payload` holds the tool and its arguments, and the call must
    match them. `executed_at` + `result` are set when it runs, so it is never used twice
  - at most one pending approval per (application, action) (partial unique index); `decided_by` and
    `decided_at` are both set exactly when the status is not `pending`
  - `decided_by` is `user:<user id>` (amended 2026-12-18; decisions made before Phase 4 keep
    `slack:<Slack member id>`); the audit entry also records the Slack member id
  - `slack_channel` + `slack_ts` identify the message the approval was posted in (amended 2026-12-16)
- LangGraph checkpoint tables (`checkpoints`, `checkpoint_blobs`, `checkpoint_writes`,
  `checkpoint_migrations`), owned by `langgraph-checkpoint-postgres` and created by the Phase 3 migration
- `calls` (id, agency_id, application_id, provider, status, started_at, ended_at, transcript jsonb,
  turn_latencies_ms int[], cost_inr numeric, recording_enabled bool default false, recording_url,
  consent_status, consent_at, consent_method)
- `scorecards` (id, agency_id, application_id, items jsonb, overall, recommendation, created_by,
  approval_id, created_at)
  - one per application; `items` = [{criterion, rating 1–5, evidence}], `overall` 1–5,
    `recommendation` `advance` | `hold` | `reject` (amended 2026-12-27)
- `notes` (id, agency_id, application_id, body ≤ 2,000 chars, created_by, approval_id, created_at)
  (added 2026-12-27 for the MCP `add_note` tool)
- `interviews` (id, agency_id, application_id, gcal_event_id, start_at, whatsapp_status)
- `audit_log` (id, agency_id, actor, action, payload jsonb, created_at)

**Embeddings:** 1536 dimensions: OpenAI `text-embedding-3-small` (production), or Gemini
`gemini-embedding-001` at `output_dimensionality=1536` (development, free tier). Vectors from
different models are not comparable: changing the embedding model requires re-embedding all stored
vectors (the `embedding_model` column records which model produced each).

## 4. Components

### Infrastructure dependencies (purpose)
| Dependency | Purpose |
|---|---|
| Postgres 16 + pgvector | System of record, vector search, LangGraph checkpoints |
| RabbitMQ | Background job processing only (parsing, scoring, call post-processing) |
| Redis | Caching, rate limiting, temporary state, distributed coordination (locks) |
| Langfuse Cloud | LLM tracing, cost and latency. Configurable so self-hosting can be added later; not in local Docker Compose |
| S3 (local filesystem in dev) | Resume and recording storage |

### Providers (configurable, behind thin interfaces)
- **LLM:** Anthropic primary, OpenAI alternative — all calls via `core/llm.py`. Development
  uses the Gemini free tier (`gemini-3.5-flash-lite`) for cost
- **Embeddings:** OpenAI `text-embedding-3-small`; Gemini `gemini-embedding-001` (1536 dims) in
  development
- **Gemini free tier: synthetic data only.** Google may use free-tier inputs and outputs to improve
  its products (human reviewers may read them). The app refuses Gemini when `ENVIRONMENT=production`
- **Telephony:** Exotel first (India), interface allows Twilio later

### Services
- **API (FastAPI):** auth, jobs, application upload, shortlist (`POST /jobs/{job_id}/shortlist?k=5`,
  recruiter-triggered: posts the job's top-k scored candidates to Slack), approvals (Slack callback
  `POST /slack/events`), call webhooks, metrics. Slack requests verified with the signing secret; only
  Slack members linked to an active user (`users.slack_user_id`) can decide (amended 2026-12-18,
  replacing the `SLACK_APPROVER_USER_IDS` list).
- **Workers (RabbitMQ):** `resume.parse`, `application.score`, `approval.resume`, `call.postprocess`.
  Retries + dead-letter queue.
- **Agent (LangGraph), graph `screening_pipeline`** (amended 2026-12-16):
  - Scoring, per application in the `application.score` worker (no checkpointer: a few seconds,
    retried whole): `load_context → extract_requirements → score_requirements → aggregate`.
  - From the shortlist on, one checkpointed thread per application (thread id = application id),
    started by the recruiter's shortlist request: `load_context → request_approval(call)
    → place_call → [voice] → build_scorecard → request_approval(ats_write) → write_ats (MCP)
    → propose_slots → request_approval(booking) → book_interview → request_approval(message)
    → notify_whatsapp`. Each `request_approval` creates the approval and waits in `interrupt()`;
    the Slack callback records the decision and the `approval.resume` worker resumes the thread.
    Phase 3 ends the thread after the call decision; Phase 7b adds `place_call`.
  - ATS writes (amended 2026-12-27, Phase 5): a separate graph `ats_write`, one checkpointed thread
    per approval (thread id `ats_write:<approval id>`): `load_context → await_approval (interrupt)
    → write_ats (MCP) → record_result`. Phase 7c's `build_scorecard` starts these threads; in
    Phase 5 a development-only CLI (refused in production) proposes the write.
  - Postgres checkpointer so runs survive restarts.
- **MCP ATS server:** tools `list_jobs`, `get_application`, `update_stage`, `add_scorecard`, `add_note`.
  The "ATS" is the HireOps database exposed through MCP. Typed inputs, validation, audit logging.
  (Amended 2026-12-27:) built with the official `mcp` SDK's `MCPServer` (the 2.x name of FastMCP),
  as its own process serving Streamable HTTP. Every write tool requires an approved, unused
  `ats_write` approval for the same application, tool and arguments, enforced by the server for
  every caller. Clients send short-lived bearer JWTs issued for the MCP server only: recruiters
  get one from `POST /auth/mcp-token`; the agent signs its own with a separate secret.
  `get_application` never returns candidate email, phone or resume text.
- **Voice bot (Pipecat):** WebRTC transport in dev, Exotel for phone → VAD → STT → LLM → TTS.
  Per-turn latency logged. Consent prompt before any recording. Hinglish mode via config.
- **Auth & authorization:** one agency, multiple recruiter accounts with roles. Dashboard, approval
  and API endpoints are protected. Important actions written to `audit_log`. (Phase 4, decided
  2026-12-18:)
  - Session: a FastAPI-issued JWT (HS256, 8 hours, no refresh) in an httpOnly, SameSite=Lax cookie;
    CSRF double-submit (`hireops_csrf` cookie echoed in `X-CSRF-Token`) on POST/PATCH/DELETE.
    Logout deny-lists the token's id in Redis until it expires.
  - Roles: `recruiter` (jobs, uploads, shortlists, Slack approvals once linked) and `admin`
    (everything a recruiter can do, plus user management).
  - Login rate limit (amended 2026-12-18): 5 failed logins per email within 15 minutes → 429,
    counted atomically in Redis.
  - User management (amended 2026-12-18): a CLI creates the first admin (password at a hidden
    prompt); admins use `POST /users`, `GET /users`, `PATCH /users/{id}` (role, is_active,
    slack_user_id). The last active admin can't be demoted or deactivated.
- **Web (Next.js):** login, pipeline board, candidate page, metrics page.

### Compliance (review required before deployment)
Candidate consent to calls/recording, data retention and deletion, and applicable Indian privacy
(DPDP Act 2023) and telecom (TRAI) rules must be reviewed before any real deployment. Technical
implementation alone does not establish legal compliance. Shortlists send candidate names, titles,
scores and scoring summaries to the agency's Slack workspace: include Slack as a processor in that
review.

## 5. Build plan — three shippable slices

### Slice 1 — Screening MVP (target: weeks 1–3, then put on resume and start applying)
**Phase 0 — Foundation**
- `uv` project in `backend/`, ruff, pytest, pre-commit, `.gitignore`
- `infra/docker-compose.yml`: Postgres 16 + pgvector, Redis, RabbitMQ (no Langfuse — Cloud is used)
- FastAPI app with `/health`; config via pydantic-settings; `.env.example`
- Alembic with a minimal baseline migration (enables the `vector` extension; no domain tables)
- GitHub Actions workflow on every PR: ruff, pytest (with Postgres/Redis/RabbitMQ service containers)

Acceptance criteria:
- ✅ `docker compose -f infra/docker-compose.yml up -d` starts all three services healthy
- ✅ `alembic upgrade head` then `alembic downgrade base` both succeed; a test covers this
- ✅ `GET /health` returns 200 with per-dependency status when Postgres, Redis and RabbitMQ are reachable,
  and 503 naming the failed dependency when any is down; both cases tested
- ✅ `ruff check` and `ruff format --check` pass
- ✅ `pytest` passes locally and in GitHub Actions on a pull request
- ✅ No secrets in the repo; `.gitignore` covers `.env`, secrets, resumes, recordings, generated data, build artifacts

**Phase 1 — Intake & parsing**
- Tables: `agencies`, `jobs`, `candidates`, `applications`, `audit_log` (single seeded agency until Phase 4)
- 30 synthetic resumes + 5 JDs generated into `data/` (git-ignored; generator script committed)
- Upload endpoint → storage → publish `resume.parse` → worker: PDF text → LLM `CandidateProfile` → save + embedding
- ✅ 30 resumes parsed; failures retried, then dead-lettered

**Phase 2 — Scoring agent + evals**
- LangGraph scoring with per-requirement verbatim evidence quotes (validated against resume text)
- Eval set: 100 resume–JD pairs labeled by the developer (start 30, grow to 100)
- Deterministic eval tests (run on every PR); LLM evals run manually or on a schedule
- Reports: precision@5, rank correlation vs labels, latency, cost per candidate → `evals/results/`
- ✅ Eval report generated; deterministic eval tests in CI

**Phase 3 — Slack approval**
- Table: `approvals`. LangGraph `interrupt()` → Slack Approve/Reject → callback resumes graph
- ✅ Server killed mid-wait, restarted, approval still resumes correctly
- **Slice 1 ship:** README with eval table, on resume. The deployed demo moved to Phase 9
  (amended 2026-12-18: Slice 1 ships as a public repo with local Docker Compose; AWS deploy stays in Phase 9)

### Slice 2 — Platform (target: weeks 4–5)
**Phase 4 — Auth & roles**
- Table: `users`. Login, protected endpoints, role checks, audit entries for approvals and writes;
  Slack approvers are linked users; login rate limit; user management (CLI + admin endpoints)
- ✅ Unauthenticated and wrong-role requests rejected (tested)

**Phase 5 — MCP ATS server**
- Table: `scorecards` (and `notes`). MCPServer (formerly FastMCP) with the 5 tools; agent consumes
  via MCP; writes gated by approval
- ✅ Tested with MCP Inspector and from the agent; every write audit-logged

**Phase 6 — Dashboard**
- Next.js: login, pipeline board, candidate detail (profile, evidence, approvals), metrics
- ✅ Usable by someone who isn't the developer

### Slice 3 — Voice & scheduling (target: weeks 6–9)
**Phase 7 — Voice screening**
- 7a: Pipecat bot in browser (WebRTC), job's screening questions, barge-in, human-handoff intent
- 7b: Table: `calls`. Exotel outbound calls behind a telephony interface, triggered after approval
- 7c: Consent flow (recording off until consent), transcript → Scorecard → approval → ATS; Hinglish mode
- ✅ 20 scripted test calls: p50/p95 turn latency, interruption handling success, cost per call

**Phase 8 — Scheduling & WhatsApp**
- Table: `interviews`. Google Calendar OAuth, propose 3 slots, book after approval; WhatsApp template after approval
- ✅ End-to-end: upload → approved, booked interview → approved WhatsApp sent

**Phase 9 — Ship**
- AWS (EC2 + Docker Compose, S3), HTTPS, secrets via environment, DB backups, Langfuse Cloud tracing
- README (architecture diagram, eval table, trade-offs), `docs/REPORT.md`, 90-second demo video
- Compliance review checklist completed
- Rotate every secret before the repo goes public or is deployed (Slack bot token and signing
  secret, ngrok token, LLM and embedding keys, `JWT_SECRET`, database and broker passwords)
  (added 2026-12-27: development secrets were not rotated during Phase 4)

## 6. Open decisions (must be resolved before the named phase)
- ~~**Before Phase 4:** auth method and role set~~ **Resolved 2026-12-18:** FastAPI-issued JWT in an
  httpOnly cookie; roles `admin` and `recruiter` (details in §4, Auth & authorization).
- **Before Phase 7b:** confirm Pipecat's current Exotel support in official docs; if absent, decide on a custom serializer or temporary Twilio use
- ~~**Before Phase 2:** confirm definition of "deterministic eval"~~ **Resolved 2026-12-15:** non-LLM
  checks (evidence quotes exist verbatim in `resume_text`, schema validity, score ranges) plus recorded
  LLM fixtures replayed in tests, run on every PR. Live LLM evals run manually (Gemini free tier).
