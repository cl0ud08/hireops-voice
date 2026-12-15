# Design decisions

One entry per non-trivial choice. Rewrite in your own words over time: these are your interview answers.

### 2026-12-15: Documentation precedence
- **Context:** SPEC, CLAUDE.md and PROMPTS.md had drifted apart (e.g. Phase 0 scope).
- **Decision:** SPEC.md > CLAUDE.md > PROMPTS.md; contradictions are flagged, never silently resolved.
- **Alternatives:** a single combined doc (harder for Claude Code to use as memory).
- **Trade-off:** three files must be kept in sync.

### 2026-12-15: Minimal Phase 0 migration
- **Context:** whether to create the whole schema up front.
- **Decision:** baseline migration only enables pgvector; each phase adds its own reversible, tested migration.
- **Alternatives:** full schema in Phase 0 (locks in guesses before features exist).
- **Trade-off:** more migrations, but each is small and matches real needs.

### 2026-12-15: Langfuse Cloud
- **Context:** self-hosted Langfuse needs extra services (e.g. ClickHouse, object storage).
- **Decision:** Langfuse Cloud now, configured through environment so self-hosting can be added later.
- **Alternatives:** self-host in Docker Compose (heavier local setup).
- **Trade-off:** trace data leaves the machine; only synthetic data is used, so acceptable for the MVP.

### 2026-12-15: Approval for every external side effect
- **Context:** the earlier graph wrote to the ATS before approval, and CLAUDE.md allowed an auto_approve flag.
- **Decision:** recruiter approval before calls, ATS writes, bookings and messages; graph is
  build_scorecard → approval → write_ats; no production auto-approve; mocks only in tests.
- **Alternatives:** approval only at shortlist (faster, but agents acting unchecked on candidates).
- **Trade-off:** more recruiter clicks in exchange for safety and auditability.

### 2026-12-15: LLM and embedding providers
- **Decision:** Anthropic primary, OpenAI alternative, via core/llm.py; embeddings OpenAI
  text-embedding-3-small (1536 dims), with the model name stored per vector.
- **Alternatives:** a single provider for everything (Anthropic offers no embeddings API).
- **Trade-off:** two provider accounts; changing the embedding model requires re-embedding.

### 2026-12-15: Single agency, multiple recruiters, tenant-ready schema
- **Decision:** auth, roles, protected endpoints and audit logs in the MVP; agency_id on domain tables;
  no multi-agency onboarding or billing.
- **Trade-off:** slightly more schema now to avoid a painful migration later.

### 2026-12-15: Redis and RabbitMQ responsibilities
- **Decision:** RabbitMQ for background jobs only; Redis for caching, rate limiting, temporary state and locks.
- **Trade-off:** two infrastructure services, each with one clear job.

### 2026-12-15: Exotel first, with explicit recording consent
- **Decision:** Exotel behind a telephony interface (Twilio possible later). Recording off by default and
  enabled only after recorded consent. Indian privacy and telecom compliance to be reviewed before deployment.
- **Trade-off:** Exotel support in Pipecat must be verified before Phase 7b.

### 2026-12-15: Evals in CI
- **Decision:** every PR runs ruff, pytest, integration tests and deterministic eval tests; LLM evals run
  manually or on a schedule. Reports track precision@5, latency, interruption handling and cost per candidate.
- **Trade-off:** LLM regressions are caught on schedule rather than per PR, in exchange for cost control.

### 2026-12-15: Three shippable slices
- **Context:** the main goal is getting interviews; a finished slice is worth more than an unfinished whole.
- **Decision:** Slice 1 (screening + evals + Slack approval) ships first and goes on the resume; then
  platform (auth, MCP, dashboard); then voice and scheduling.
- **Trade-off:** voice, the most distinctive feature, comes last; the earlier slices are still complete products.

### 2026-12-15: Phase 0 — `/health` design (draft: rewrite in your own words)
- **Decision:** Postgres, Redis and RabbitMQ are probed concurrently, each with a 2 s timeout;
  200 when all are reachable, otherwise 503 listing the failed dependencies. The response holds
  only fixed strings (`ok` / `unreachable`); exception text is never returned and only the
  exception type is logged, because driver errors can embed connection URLs and passwords.
  RabbitMQ uses plain `aio_pika.connect` (`connect_robust` would retry forever).
- **Alternatives:** sequential checks (slower, worst case 6 s); returning error messages (leaks
  credentials); a health-check library (more dependency for three probes).
- **Trade-off:** a new AMQP connection per health request; fine for an MVP, revisit if `/health`
  is polled very frequently.

### 2026-12-15: Phase 0 — app factory and fail-fast settings (draft)
- **Decision:** `create_app(settings)` plus a module-level `app` for `fastapi dev`. The engine and
  Redis client live in the FastAPI lifespan, not at module level. `DATABASE_URL`, `REDIS_URL` and
  `RABBITMQ_URL` are required with no defaults; Langfuse keys are optional (`LANGFUSE_BASE_URL`,
  the name used by the current Langfuse Python SDK) and the secret key is a `SecretStr`.
- **Alternatives:** env-var monkeypatching in tests (global state, cache clearing); default URLs in
  code (credentials in the repo, silent misconfiguration).
- **Trade-off:** a local `.env` (copied from `.env.example`) is required before anything runs.

### 2026-12-15: Phase 0 — tests use real services, in a separate `_test` database (draft)
- **Decision:** tests run against real Postgres/Redis/RabbitMQ (compose locally, service containers
  in CI). "Dependency down" is produced by pointing one URL at a closed port, not by mocks. Tests
  use `<db>_test`, created on demand by a fixture, because the migration test runs `downgrade base`.
  Tests fail, rather than skip, when services are down.
- **Alternatives:** mocks (fast but don't prove connectivity); testcontainers (slower, more
  machinery); a compose init script for the test DB (only runs on a fresh volume).
- **Trade-off:** `pytest` needs `docker compose up` first.

### 2026-12-15: Phase 0 — infrastructure and CI details (draft)
- **Decision:** images `pgvector/pgvector:pg16`, `redis:7-alpine`, `rabbitmq:4-management`
  (management UI for inspecting dead-letter queues from Phase 1); all ports bound to 127.0.0.1;
  local-only dev credentials as overridable compose defaults. Alembic lives in `backend/migrations/`
  and takes its URL from settings, never from `alembic.ini`. CI runs on pull requests and pushes to
  `main`; secret scanning is pre-commit `detect-private-key` only (no gitleaks).
- **Alternatives:** gitleaks (broader detection, one more tool); CI on PRs only (no signal for `main`).
- **Trade-off:** `detect-private-key` catches private keys but not API tokens; `.gitignore`,
  required-env settings and review cover the rest.

### 2026-12-15: Phase 1 — known limitations (accepted MVP trade-offs)
- **Unauthenticated uploads:** `POST /jobs` and uploads have no auth until Phase 4; they act on the
  single seeded agency as actor `api:anonymous`. Acceptable because the API runs on localhost only.
  `current_agency_id()` in `api/deps.py` is the one place Phase 4 replaces.
- **No candidate de-duplication:** every upload creates a new candidate row, even for a person who
  already applied to another job. Merging candidates (e.g. by email after parsing) is deferred.
- **No transactional outbox:** the upload commits its rows, then publishes `resume.parse`. If the
  publish fails, the client gets 503 with the application id and the application stays `received`.
  An outbox table (not in SPEC) would close this gap; deferred.
- **Uploads without Content-Length are fully received before rejection:** Starlette applies no size
  limit to uploaded files. The endpoint rejects early on `Content-Length` and enforces the exact limit
  while reading, but a client that omits the header is received in full first. Fix in Phase 9 with a
  reverse-proxy body size limit (e.g. nginx `client_max_body_size`).
- **Lazy broker connection:** the API connects to RabbitMQ on the first upload (so it can start, and
  `/health` can report RabbitMQ as down, without RabbitMQ). The first upload is slightly slower.
