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

### 2026-12-15: Phase 1 — Gemini free tier as the development provider
- **Decision:** add Gemini to `core/llm.py` behind the existing LLM and embeddings interfaces:
  `gemini-3.5-flash-lite` for structured output and `gemini-embedding-001` at
  `output_dimensionality=1536`, so `candidates.embedding vector(1536)` is unchanged.
  `.env.example` selects it for development (`LLM_PROVIDER=gemini`, `EMBEDDING_PROVIDER=gemini`,
  `WORKER_PREFETCH=1`); code defaults stay Anthropic/OpenAI, so a configuration that omits the
  provider never sends data to the free tier.
- **Why:** no budget for paid APIs during development; the free tier costs nothing.
- **Alternatives:** paid Anthropic + OpenAI (the production choice, about $0.05 for the 30-resume
  run); a local model (no free structured-output quality to match; more machinery).
- **Trade-offs:** free-tier rate limits (per project, shown only in AI Studio; daily quota resets at
  midnight Pacific) mean prefetch 1, and a 429 goes through the delay retry queues; an exhausted
  daily quota ends in `parse_failed` and the resume is re-uploaded later. Logged costs are Google's
  paid list prices (confirmed on the official pricing page on 2026-12-15:
  `gemini-3.5-flash-lite` $0.30 input / $2.50 output per 1M tokens, output including thinking;
  `gemini-embedding-001` $0.15 per 1M) labelled `estimated_paid_tier_cost_usd`: what production
  would pay, not what was billed.

### 2026-12-15: Phase 1 — Gemini free tier: synthetic data only, refused in production
- **Decision:** only synthetic data ever goes through the Gemini free tier. `create_llm` and
  `create_embedder` refuse Gemini when `ENVIRONMENT=production`.
- **Why:** the Gemini API Additional Terms (effective 2026-03-23) say Google uses free-tier
  ("Unpaid Services") inputs and outputs to improve its products, human reviewers may read them,
  and "Do not submit sensitive, confidential, or personal information to the Unpaid Services".
  Resumes are personal data.
- **Alternatives:** a documentation-only rule (easy to break by accident); paid Gemini (no product
  use of data, but costs money, so not needed now).
- **Trade-off:** using paid Gemini in production later means lifting the guard deliberately.

### 2026-12-15: Phase 1 — Gemini integration details
- **`generate_content`, not the Interactions API:** Google recommends Interactions for new projects
  but calls `generate_content` "legacy" and "fully supported", with no end date. Every field we
  rely on (`response_json_schema`, finish reason, prompt feedback, token usage including thinking)
  is verified in google-genai 3.9.0; the free-tier Interactions API stores requests for a day by
  default. Migrate when `generate_content` gets a deprecation date.
- **Stop reason before validation:** as for Anthropic, `MAX_TOKENS`, safety or other stops and a
  blocked prompt are permanent; invalid JSON is transient. 408/409/429/5xx are transient (429
  covers both per-minute and daily quota); other 4xx permanent. SDK retries limited to one.
- **Schema:** nested models inlined and `default` keys dropped before sending, keeping to the
  JSON Schema subset Google documents.
- **Embeddings:** task type `SEMANTIC_SIMILARITY` for now (Phase 2 may move to separate
  query/document types, which needs an interface change). Vectors are normalized in code: Google's
  docs require it below the native 3072 dimensions. The Developer API does not support
  `auto_truncate=False`, so input over 6,000 characters (a conservative bound for the 2,048-token
  limit) is rejected before sending, and a response flagged truncated is a permanent error.
  Responses carry no token counts, so embedding tokens are estimated (characters / 4) and marked
  `embedding_tokens_estimated` in the audit entry.
- **Tests:** the SDK uses httpx2, so tests inject an httpx2 mock transport as for the other
  providers. google-genai reads no base-URL variable, so `core.llm.GEMINI_BASE_URL` is a test-only
  override that points unmocked requests at a closed local port.

### 2026-12-15: Phase 1 — re-embedding when the embedding model changes
- **Decision:** vectors from different embedding models (Gemini in development, OpenAI in
  production) are never compared. `candidates.embedding_model` records each vector's model;
  Phase 2 matching must filter on it, and switching models means re-embedding stored candidates.
- **Alternatives:** one model everywhere (costs money in development); a dimension or table per
  model (schema change the MVP does not need).
- **Trade-off:** no re-embedding job exists yet; development data is synthetic and can be
  regenerated, so one is deferred until real data needs it.

### 2026-12-15: Phase 1 — queue topology and retry policy (draft)
- **Decision:** one direct exchange; quorum queues `resume.parse`, `resume.parse.retry.<delay>ms`
  (message TTL, then dead-lettered back to `resume.parse`) and `resume.parse.dlq`. Delays come
  from `RESUME_PARSE_RETRY_DELAYS_MS` (default 10 s, 60 s); attempts = 1 + number of delays, counted
  in an `x-attempt` header. The main queue dead-letters rejected messages (malformed bodies, or a
  failure while routing a failure) to the DLQ. Publishes use confirms and `mandatory`.
- **Why:** delayed retries without the delayed-message plugin; nothing is lost silently.
- **Alternatives:** the delayed-message exchange plugin (extra plugin to install); requeue with
  immediate redelivery (hammers a rate-limited provider); SDK-only retries (lost on worker restart).
- **Trade-off:** queue arguments cannot change in place, so retry queues are named by delay;
  changing the main queue's arguments means deleting it once (done locally when the DLX was added).

### 2026-12-15: Phase 1 — failure classification and idempotency (draft)
- **Decision:** transient (LLM timeouts, connection errors, 408/409/429/5xx, malformed structured
  output, database or storage I/O) goes to the next retry queue; permanent (invalid, empty,
  image-only or over-long PDFs, refusals and safety blocks, truncated output, other 4xx, an empty
  profile, anything unexpected) and exhausted retries set `parse_failed`, write a
  `resume.parse_failed` audit entry (error type, attempts; no resume content) and go to the DLQ.
  Messages are acked only after the outcome is stored or re-published. The worker skips any
  application not in stage `received`, and re-checks the stage under a row lock before writing.
- **Why:** retrying a permanent error wastes quota and delays the failure signal; at-least-once
  delivery needs idempotent processing.
- **Trade-off:** a duplicate delivery racing the first can cost one extra LLM call; the row lock
  keeps the stored result single.

### 2026-12-15: Phase 1 — storage, PDF text and `resume_text` (draft)
- **Decision:** resumes are stored under `resumes/<agency_id>/<random>.pdf` (never the uploaded file
  name) with atomic writes; keys that escape the storage root are rejected. Text extraction uses
  pypdf, at most 20 pages and 50,000 characters, and never truncates: over-limit, encrypted, invalid
  or text-free PDFs fail permanently (no OCR in the MVP). The extracted text is stored in
  `candidates.resume_text` (SPEC §3 amended) so Phase 2 can check evidence quotes against it.
- **Alternatives:** re-extract text in Phase 2 (two extractions can disagree); OCR (more machinery).
- **Trade-off:** scanned resumes are rejected until OCR is added.

### 2026-12-15: Phase 1 — `core/llm.py` design (draft)
- **Decision:** one module behind the LLM and embedding interfaces. Default LLM
  `claude-haiku-5-5` at low effort, configurable. Structured output is checked for stop reasons
  (refusal, truncation, safety) before validation, so those are permanent rather than retried. SDK
  retries are limited to one, as the queue handles longer outages. Each call is traced in Langfuse
  (when keys are set) and logged with tokens, latency and cost; prompts and outputs never appear in
  logs. Costs come from a list-price table; unknown models log no cost.
- **Tests:** the anthropic, openai and google-genai SDKs send requests through httpx2, which httpx
  mocking libraries cannot intercept, so tests inject an httpx2 mock transport. A suite-wide guard
  points every SDK at a closed local port and removes provider keys, so an unmocked call fails
  locally instead of reaching a paid API.
- **Trade-off:** the price table needs updating when list prices change.

### 2026-12-15: Phase 1 — synthetic data generator (draft)
- **Decision:** `backend/scripts/generate_synthetic_data.py` writes 30 resumes (Indian names and
  cities via Faker en_IN, four layouts: classic, two-column, table, minimal), 5 JDs as `POST /jobs`
  bodies, 4 bad files and a `manifest.json` with the ground truth, into git-ignored `data/`.
  Deterministic: the same seed gives byte-identical files.
- **Manifest = what the PDF prints:** the first real run showed the manifest recorded a summary
  for the table layout (which prints none) and highlights without the full stops the minimal layout
  prints. Fixed the same day: renderers and manifest share helpers, the PDFs stay byte-identical,
  and a test checks every manifest value appears in each PDF as written
  (`evals/results/2026-12-15-phase1-parse-gemini.md`).

### 2026-12-15: Phase 2 — "deterministic eval" defined (SPEC §6 resolved)
- **Decision:** deterministic evals are non-LLM checks (every evidence quote exists verbatim in
  `resume_text`, outputs validate against their schemas, scores are in range) plus recorded LLM
  responses (fixtures) replayed through the real scoring graph. They run on every PR. Live LLM evals
  (precision@5, rank correlation, latency, cost) run manually with the Gemini free tier, via a
  `workflow_dispatch`-only workflow; no repository secret and no schedule for now.
- **Why:** per-PR checks must be free, fast and repeatable; live model quality is measured on demand.
- **Alternatives:** live evals on every PR (cost, rate limits, flaky); a scheduled run (needs a
  repository secret that sends data from CI).
- **Trade-off:** a model or provider regression shows up only when a live run is made; a prompt
  change shows up immediately, because fixtures are keyed by prompt and stop replaying.

### 2026-12-15: Phase 2 — requirements stored per job
- **Decision:** `jobs.requirements` (jsonb) and `jobs.requirements_model` (SPEC §3 amended). The
  first scoring run for a job extracts the requirement list once, under a row lock, and every
  application for that job is scored against it.
- **Why:** extracting per application costs one extra LLM call per candidate and scores candidates
  for the same job against slightly different lists, which makes rankings inconsistent.
- **Alternatives:** use the recruiter's must-haves/nice-to-haves verbatim (misses requirements that
  are only in the JD text); cache in Redis (lost on restart, not auditable).
- **Trade-off:** editing a job's requirements later needs re-scoring; not built in the MVP.

### 2026-12-15: Phase 2 — application.score worker chained after parsing
- **Decision:** after a resume is stored, the parse worker queues `application.score`; a scoring
  worker runs the graph and sets `scored` (score, rationale, audit with tokens and cost) or
  `score_failed`. Both workers share one consumer (`workers/consumer.py`) and one topology shape
  per queue (retry queues + DLQ); the retry schedule setting is now `WORKER_RETRY_DELAYS_MS`.
- **Why:** Phase 3 posts a shortlist, which needs scores in the database; SPEC §4 lists the worker.
- **Hand-off safety:** the publish happens after the parse commits. If it fails, the parse
  message is retried, finds the application already `parsed`, and queues scoring again; scoring
  is idempotent (skips anything not `parsed`, re-checks under a row lock).
- **Alternatives:** a transactional outbox table (stronger, more machinery); publishing before
  commit (the scorer could see the application before it is `parsed` and skip it for good).
- **Trade-off:** a rare duplicate scoring message can cost one extra LLM call; only one result
  is stored.

### 2026-12-15: Phase 2 — keyword baseline in the eval report
- **Decision:** a deterministic, no-LLM scorer (`evals/baseline.py`): per recruiter requirement,
  1 if the term is in a work-experience bullet, 0.5 if only in skills or profile, 0 if missing;
  same weights as the LLM scorer (must 2, nice 1). The report shows its precision@5 and Spearman
  beside the LLM's, on the same pairs and labels, labelled "keyword baseline".
- **Why:** the LLM scorer's numbers mean little without a floor; if a keyword match ranks as
  well, the LLM cost and latency are not buying ranking quality.
- **Alternatives:** embedding similarity as the baseline (needs embedding calls; less transparent).
- **Trade-off:** it relies on the synthetic layouts' section headings; it is an eval tool only,
  never used for real scoring. It reads labels and never writes them (tested).

### 2026-12-16: Phase 2 — first live scoring eval, committed fixtures, replay tests
- **Decision:** the developer labeled 30 pairs (6 per JD). The live run on `gemini-3.5-flash-lite`
  (free tier, `--record`) is committed: 35 fixtures in `evals/fixtures/scoring/` (5 requirement
  extractions, 30 scoring calls; no repair round was needed) and the report
  `evals/results/2026-12-16-scoring-gemini-3.5-flash-lite.md/.json`. `evals/tests/test_replay.py`
  replays the fixtures through the real scoring graph on every PR: each pair reproduces its
  recorded score, every quote is verbatim in the resume, rationales validate, scores equal the
  verdict arithmetic, no fixture is stale, and the rebuilt report equals the committed JSON.
- **Report additions:** per-pair rows (label, LLM score, keyword baseline score) in the JSON, so
  replay is checked against the report and not against `labels.jsonl` (relabeling does not break
  CI; it needs a new report); and the 5 pairs where the LLM score is furthest from the label,
  with the label mapped linearly onto 0-100 (1 -> 0 ... 5 -> 100).
- **Results:** pooled Spearman 0.79 (keyword baseline 0.72); mean precision@5 0.36 for both.
  Cost per candidate (estimated paid tier) 0.0024 USD incl. parsing; scoring latency p50 2.9 s.
- **Caveat:** with 6 labeled pairs per JD, precision@5 takes 5 of 6 pairs and mostly measures how
  many relevant pairs were labeled; it cannot separate the two scorers. Spearman is the useful
  number until more pairs are labeled (the report flags precision@5 as indicative).
- **Fix:** report file names used `Path.with_suffix`, which cut dotted model names
  (`gemini-3.5-flash-lite` -> `gemini-3`); tested now.
- **Trade-off:** fixtures pin one model's answers; a prompt change requires a live re-record
  (free tier, ~2 minutes for 30 pairs).

### 2026-12-16: Phase 3 — recruiter-triggered shortlist; the graph split at the shortlist
- **Decision:** `POST /jobs/{job_id}/shortlist?k=5` posts the job's top-k scored applications
  to Slack in one message. Scoring stays in the `application.score` worker without a
  checkpointer; the shortlist starts one checkpointed `screening_pipeline` thread per
  application (thread id = application id): `load_context → create_approval → await_approval
  (interrupt) → record_decision`. SPEC §4's graph is amended to show the split.
- **Why:** a shortlist is a ranking across a job's applications, which no single application's
  graph can know when its own scoring ends. Pausing every application right after `aggregate`
  would post candidates one by one as they finish scoring, not the top 5 that precision@5 measures.
- **Alternatives:** an interrupt after `aggregate` for every application above a score threshold
  (SPEC §4 as first written); posting automatically when a job's batch finishes (no reliable
  "batch finished" signal).
- **Trade-off:** a recruiter must ask for the shortlist. Re-calling is idempotent (a failed post
  is re-sent; a larger k extends it); decided applications keep their place in the top k.

### 2026-12-16: Phase 3 — who may approve, and what a click must prove
- **Superseded 2026-12-18 (Phase 4):** the `SLACK_APPROVER_USER_IDS` list is replaced by Slack
  member ids linked to active user accounts; the message and row-lock checks below still hold.
- **Decision:** only Slack members in `SLACK_APPROVER_USER_IDS` can decide; anyone else gets a
  private "not allowed" note and nothing changes. `decided_by` = `slack:<member id>` until Phase 4.
  A click counts only if its approval was posted in that very message and channel and is still
  pending, checked under a row lock (`ck_approvals_decision_complete` and a partial unique index
  back this in the schema). The decision and its `approval.decided` audit entry commit together.
- **Why:** logins arrive in Phase 4, and anyone in the channel can see the buttons; SPEC §2 needs
  explicit *recruiter* approval. The row lock makes double clicks and racing recruiters have one
  winner.
- **Alternatives:** trust channel membership (any member approves); wait for Phase 4 auth.
- **Trade-off:** the approver list lives in config and needs a restart to change.

### 2026-12-16: Phase 3 — Slack callback via Bolt; the database, not Slack, holds the decision
- **Decision:** `POST /slack/events` is Bolt's `AsyncSlackRequestHandler`. Bolt verifies every
  request (HMAC-SHA256 of `v0:{timestamp}:{body}`, constant-time compare, 5-minute window) before
  any listener runs. `process_before_response=True`: Slack's 200 is sent when the listener ends
  (database update, one publish, one `chat.update` capped at 2 s, well inside Slack's 3 s). The
  listener records the decision, queues `approval.resume` and re-renders the message. The worker
  and the graph read the decision from the approvals table; the resume value only names which
  approval, and a resume for any other approval is refused.
- **Why:** Bolt's verification is maintained by Slack; deciding in the database first means a
  crash after the click loses nothing. Tests sign requests with the real algorithm, and turning
  verification off makes the four signature tests fail.
- **Alternatives:** our own signature check (more code to get exactly right); resuming the graph
  inside the request (slow work in Slack's 3 s window, lost if the API dies mid-resume); Socket
  Mode (no tunnel, but no signing secret, which SPEC §4 requires).
- **Trade-off:** the message update depends on Slack being reachable; if it fails, the decision
  stands and only the message is stale.

### 2026-12-16: Phase 3 — resuming through RabbitMQ, with a startup catch-up instead of an outbox
- **Decision:** an `approval.resume` worker (shared consumer: retries, DLQ) resumes the thread.
  Before consuming, it resumes every decided approval whose application still waits. Resuming is
  idempotent (a thread not waiting on that approval is left alone), so a duplicate message is
  harmless: the live run showed a rejection made while the worker was down applied by the
  catch-up, and then the queued message for it ignored (`resumed=False`).
- **Why:** it covers every gap between "decided" and "applied" (API crash between commit and
  publish, worker down, dead-lettered message) with a few lines; Phase 7's `place_call` will need
  a worker anyway.
- **Alternatives:** a transactional outbox table (stronger, more machinery); resuming inline in
  the API.
- **Trade-off:** a decision whose message was lost waits until the next worker start.

### 2026-12-16: Phase 3 — the LangGraph checkpointer
- **Decision:** `AsyncPostgresSaver` on its own small psycopg pool (the docs' required settings:
  autocommit, dict rows, no prepared statements) on the same database; `durability="sync"` (each
  checkpoint is written before the next step); strict deserialization (state holds only ids and
  strings). Migration 0004 applies the library's own migration list exactly as `setup()` does,
  its `CREATE INDEX CONCURRENTLY` statements in an autocommit block, and its downgrade drops the
  four tables; startup refuses a database older than the installed library. The checkpointer opens
  on first use, so the API starts (and `/health` reports) while Postgres is down.
- **Why:** all schema changes stay in tested Alembic migrations (CLAUDE.md), and a library
  upgrade that adds a checkpoint migration fails loudly instead of half-working.
- **Alternatives:** calling `setup()` at every startup (schema outside Alembic, not covered by
  the downgrade test); `MemorySaver` (loses waiting runs on restart: swapping it in makes the
  restart test fail).
- **Trade-off:** upgrading langgraph-checkpoint-postgres may need a new Alembic migration that
  calls `apply_checkpoint_migrations()` again. `await_approval` must keep exactly one `interrupt()`:
  resumes are matched by position, so changing it while threads wait would break them.

### 2026-12-16: Phase 3 — restart survival tested with real processes
- **Decision:** `backend/tests/test_approval_restart.py` starts the API (uvicorn) and the worker as
  separate processes against the test database, an isolated RabbitMQ topology and a fake Slack
  server, SIGKILLs them while three runs wait, starts fresh processes and sends signed clicks. A
  second test clicks while the worker is down and starts it afterwards. Done by hand on
  2026-12-16 with a real Slack workspace and ngrok as well (3 decisions, 3 applied, no duplicates).
- **Why:** SPEC's acceptance criterion is about a process dying; an in-process test only reopens
  connections. SIGKILL skips every shutdown hook, like a crash.
- **Trade-off:** about 20 s of test time, and the tests depend on free local ports.

### 2026-12-16: Phase 3 — aiohttp changes how the Gemini SDK fails
- **Decision:** `classify_sdk_error` treats aiohttp connection errors and timeouts as transient.
- **Why:** slack-bolt's async client needs aiohttp, and google-genai switches its async requests
  to aiohttp whenever it is installed; its connection errors were being classified as permanent
  (found by an existing test, `test_unmocked_gemini_request_cannot_reach_google`).
- **Alternatives:** forcing google-genai back to httpx (relies on an SDK detail that may change).
- **Trade-off:** none known; the list matches the one google-genai itself retries.

### 2026-12-18: Slice 1 ship — README claims, MIT license, pre-public secret scan
- **Decision:** the README states only measured numbers from `evals/results/`, and shows the
  results the LLM doesn't win: precision@5 ties the keyword baseline (0.36 vs 0.36), and the
  baseline has the higher Spearman on DevOps and Customer success. Features not built yet are
  marked as planned (dashed in the diagram). MIT license. The Slice 1 deployed demo moved to Phase 9
  (SPEC amended).
- **Secret scan before going public:** gitleaks 8.30.1 (Docker) over all branches, plus a grep of
  every patch for provider key patterns and secret assignments. No real secrets were found; `.env` and
  `data/` were never committed; only test placeholders (`xoxb-test-not-real`, …) and made-up Slack IDs.
  The 18 gitleaks hits were the `"key"` field of recorded scoring fixtures (a SHA-256 prefix of the
  request). `.gitleaks.toml` allowlists only that line, and only in `evals/fixtures/scoring/<24 hex>.json`
  (path AND line regex). Checked with planted fakes: the same line elsewhere and other secrets in a
  fixture are still reported. The commit author email stays as is (no history rewrite).
- **Why:** an honest README holds up better with a technical reader than a cherry-picked one. A
  narrow allowlist keeps gitleaks clean for anyone scanning the public repo without hiding real leaks.
- **Alternatives:** dropping the "key" field from fixtures (changes the fixture format and replay
  tests); allowlisting the whole fixtures folder (would hide a real key pasted there); deploying now
  (Phase 9 already owns AWS).
- **Trade-off:** the allowlist must change if the fixture key format changes. Precision@5 can't
  separate the scorers until the eval set grows toward 100 pairs.

### 2026-12-18: Phase 4 — sessions: JWT in an httpOnly cookie, checked against the database (draft)
- **Decision:** login issues an HS256 JWT (PyJWT; only HS256 accepted; `sub`, `iat`, `exp`, `jti`
  required) in the `hireops_session` cookie: HttpOnly, SameSite=Lax, Secure unless
  `AUTH_COOKIE_SECURE=false` (refused in production), 8 hours, no refresh tokens. The token holds
  only the user id: every request reloads the user and rejects missing or inactive accounts, so
  deactivation and role changes apply at once. Logout puts the `jti` on a Redis deny-list until the
  token's expiry. If Redis is unreachable, auth answers 503 (fail closed). `JWT_SECRET` (at least
  32 characters) is required when the API starts, not by workers.
- **Why:** SPEC §6 chose a FastAPI-issued JWT in an httpOnly cookie: the Phase 6 dashboard gets a
  session that page scripts can't read. A database read per request is cheap at this scale and
  removes the usual "a JWT can't be revoked" problem for deactivation.
- **Alternatives:** server-side sessions in Redis (revocation for free, but every request depends on
  Redis for the session itself); role in the token (no per-request read, but stale for 8 hours);
  Bearer tokens (scripts are simpler, but tokens end up in page JavaScript).
- **Trade-off:** one user lookup and one Redis call per request; rotating `JWT_SECRET` logs everyone
  out; no refresh, so a recruiter logs in again after 8 hours.

### 2026-12-18: Phase 4 — CSRF: SameSite=Lax plus a double-submit token (draft)
- **Decision:** login also sets `hireops_csrf` (readable by the page). Every request other than
  GET/HEAD/OPTIONS must send the same value in `X-CSRF-Token` (constant-time compare), or gets 403.
  Checked after the session (401 first).
- **Why:** cookie auth makes the browser attach the session to cross-site requests; SameSite=Lax
  stops most of them, but OWASP treats it as defence in depth only.
- **Alternatives:** SameSite=Strict only; synchronizer tokens stored server-side; Origin header checks.
- **Trade-off:** every client (dashboard, scripts, curl) must copy the cookie into a header.

### 2026-12-18: Phase 4 — passwords and the login rate limit (draft)
- **Decision:** Argon2id via `pwdlib` (`PasswordHash.recommended()`, as in FastAPI's security
  tutorial), 12 to 128 characters, verified in a worker thread. An outdated hash is replaced on
  login (`verify_and_update`). Unknown email, inactive account and wrong password return the same
  401 after the same hash work (a dummy verify). Each attempt atomically increments a per-email
  counter in Redis (`INCR` + `EXPIRE NX` in one MULTI, so the 15-minute window starts at the first
  attempt) before the password is checked; above 5 the answer is 429 with `Retry-After`. A
  successful login clears the counter. Failed logins are audited with a SHA-256 of the email, never
  the address.
- **Why:** check-then-increment let a burst of concurrent guesses through (a test fires 20 at once:
  exactly 5 are checked). Hashing on the event loop would have stalled every other request.
- **Alternatives:** bcrypt; a per-IP limit (no proxy yet, so the client IP isn't reliable);
  counting only failures (the original, non-atomic version).
- **Trade-off:** anyone who knows a recruiter's email can lock that email out for 15 minutes at a
  time (a per-IP limit at the proxy in Phase 9 would soften this). The email digest is unsalted, so
  it confirms a guessed address but doesn't reveal unknown ones.

### 2026-12-18: Phase 4 — roles, user management and Slack approvers (draft)
- **Decision:** roles `recruiter` and `admin`; admin = recruiter + user management. The first admin
  comes from `python -m hireops.cli.users create` (password at a hidden prompt, never an argument);
  admins use `POST/GET/PATCH /users`. The last active admin can't be demoted or deactivated (admin
  rows locked during the check). Slack approvals count only when the clicker's member id is linked
  to an active user (`users.slack_user_id`), checked first and inside the decision's transaction;
  `decided_by` becomes `user:<uuid>` and the audit entry keeps the Slack member id. Older
  `slack:U…` values stay and still render. `jobs.created_by` stays text (`user:<uuid>`).
- **Why:** SPEC requires recruiter approval, not channel membership; linking Slack ids to accounts
  makes deactivation stop clicks at once and ties every decision to a person. A config list needed
  a restart and knew nothing about accounts.
- **Alternatives:** keep `SLACK_APPROVER_USER_IDS`; Slack OAuth sign-in (more setup, not needed for
  one agency); only admins approve.
- **Trade-off:** someone must link each recruiter's Slack id; no self-service password change or
  reset yet (an admin deactivates and recreates).

### 2026-12-18: Phase 4 — proving every route is protected (draft)
- **Decision:** `test_access.py` lists every served route (FastAPI's `iter_route_contexts`, which
  applies router prefixes) and fails if a route is neither in `PUBLIC` (`/health`, `/auth/login`,
  `/slack/events`) nor depends on `current_user`. Every protected route is checked for 401 with no
  session and six bad sessions (expired, wrong key, `alg: none`, tampered, deleted user,
  deactivated user), 403 without CSRF, 403 for recruiters on admin routes, and that refused
  requests write nothing. Removing auth from `POST /jobs` makes these fail (checked). Tests use
  Redis database 15 and log in through the real endpoint.
- **Why:** SPEC §5's Phase 4 criterion is about *every* endpoint, including ones added later.
- **Trade-off:** new routes must be added to the test's lists.

### 2026-12-18: Phase 4 — known limitations (accepted)
- `/docs`, `/redoc` and `/openapi.json` stay public (no data); decide before deployment (Phase 9).
- FastAPI parses a multipart body before dependencies run, so an unauthenticated upload is read
  (not stored) before the 401. The body-size limit at the proxy (Phase 9) bounds it.
- Login lockout per email can be triggered by anyone who knows the address (see above).
- Single agency: every user belongs to the seeded agency; the CLI has no `--agency` option.
- gitleaks: a second allowlist entry covers one fake test secret (`test_config.py`) that was pushed
  on this branch, scoped to that file and that exact line; history scans report no leaks again.
  Both entries now match `gitleaks dir` paths (absolute) as well as `gitleaks git` ones.

### 2026-12-27: Secrets handling — rotation deferred, secrets files off-limits to tools
- **Decision:** development secrets are not rotated now; rotating every secret is a Phase 9
  checklist item in SPEC, before the repo goes public or is deployed. CLAUDE.md now forbids reading,
  printing, grepping or scanning `.env` or any secrets file; such files are checked by name only and
  scanners run with `.env` excluded (the documented gitleaks command scans git history, which never
  contains the git-ignored `.env`).
- **Why:** the keys are development-only and the repo is private; keeping secret values out of tool
  output keeps them out of logs and transcripts.
- **Alternatives:** rotate now (churn with no exposure today); allow scanning `.env` to catch
  mistakes (exposes the values to tool output).
- **Trade-off:** a misplaced secret inside `.env` itself cannot be detected by tooling; rotation
  before Phase 9 covers any earlier exposure.

### 2026-12-27: Phase 4 — `set-password` CLI command
- **Decision:** `python -m hireops.cli.users set-password --email <email>` finds the user by
  normalized (lower-case) email, reads the new password twice at a hidden prompt, stores a new
  Argon2 hash with a `user.password_reset` audit entry (actor `cli:users`, payload only the user
  id) in one commit, then deletes that email's login failure counter in Redis. A deactivated user
  can be given a password but stays unable to log in (the command says so).
- **Why:** the known limitation "no password reset yet" left a locked-out admin with no recovery
  except recreating the account; whoever can run the CLI already has database access.
- **Alternatives:** an admin `POST /users/{id}/password` endpoint (more surface, not needed yet);
  self-service reset by email (outside SPEC).
- **Trade-off:** sessions issued before the reset stay valid until they expire (8 hours); revoking
  them would need a per-user token version.

### 2026-12-27: Phase 5 — `mcp` 2.x `MCPServer`, not FastMCP (draft)
- **Decision:** `mcp>=2.4.1,<3`. In 2.x the SDK's FastMCP class is `MCPServer`
  (`from mcp.server import MCPServer`); `mcp.server.fastmcp` was removed with no alias. SPEC,
  CLAUDE.md and PROMPTS said "FastMCP": flagged and amended to "MCPServer (formerly FastMCP)".
  Imports and signatures were checked against the installed 2.4.1, not only the docs.
- **Why:** 1.x is maintenance-only; 2.x implements the 2026-07-28 protocol and still serves
  older clients.
- **Alternatives:** pin `mcp<2` to keep the FastMCP name (no new fixes).
- **Trade-off:** most tutorials still show `FastMCP`; the SDK's own docs are the reference.

### 2026-12-27: Phase 5 — schema: scorecards, notes, single-use `ats_write` approvals (draft)
- **Decision (migration 0006):** `scorecards` (one per application; items as
  [{criterion, rating 1–5, evidence}], overall 1–5, recommendation advance | hold | reject) and
  `notes` (body 1–2,000 characters; not in SPEC before, amended). Both record `created_by` (the MCP
  principal) and the `approval_id` their write used (unique). `approvals` gains action
  `ats_write`, `payload` (the tool and its arguments; required exactly for `ats_write`), and
  `executed_at` + `result`, set together and only on an approved row. New stages `screened` and
  `not_selected`.
- **Why:** the approval names the exact call it authorizes, so an approval for one note can't be
  replayed for another write; the stored result lets an identical retry return the same answer.
  Notes in `audit_log` would break its "ids only" rule.
- **Alternatives:** a separate pending-writes table (one more join for the same data); note text
  in the audit log.
- **Trade-off:** the existing "one pending approval per application and action" index means one
  pending ATS write per application at a time. Downgrade deletes Phase 5 rows and moves
  `screened` / `not_selected` back to `call_approved` (the earlier stage of `not_selected` is lost).

### 2026-12-27: Phase 5 — the approval gate lives in the ATS service, for every caller (draft)
- **Decision:** `mcp_ats/service.py` holds the five operations as plain async functions; the MCP
  server only adapts them. A write needs the id of an `ats_write` approval that belongs to the
  caller's agency and the same application, is approved, names this tool, and whose stored
  arguments equal the call's after both go through the same Pydantic model (so whitespace or key
  order can't make a difference). The approval row is locked (`FOR UPDATE`) for the whole write;
  the write, `executed_at` + `result`, and an `ats.<tool>` audit entry (ids, from/to stage,
  `approved_by`, SHA-256 of the arguments; never note text or scorecard content) commit together.
  The same approval with the same arguments returns the stored result without writing (safe
  retry); with other arguments it is refused. Refusals change nothing and are audited as
  `ats.write_refused` with a reason code. `update_stage` follows a transition table
  (`call_approved`/`screened` → `not_selected`); `add_scorecard` needs `call_approved`, writes
  one scorecard and moves the application to `screened` in the same transaction.
- **Why:** SPEC §2 requires recruiter approval for every ATS write. Enforcing it in the server,
  not only in the agent, also covers Inspector, Claude Desktop or any other client holding a
  recruiter's token, which may be driven by a model.
- **Checked:** removing the `_check_approval` call makes 9 tests fail (every refusal case, the
  other-agency case and the reused-approval case).
- **Alternatives:** gate only in the agent (any other client could write); recruiters write
  directly without approval (an LLM client with their token would too).
- **Trade-off:** a recruiter using Inspector also needs an approval per write; a refused write
  for a stale stage leaves the approval unused, and a new proposal is needed if the stage moved.

### 2026-12-27: Phase 5 — the MCP server: own process, Streamable HTTP, bearer tokens only (draft)
- **Decision:** `python -m hireops.mcp_ats` serves `MCPServer("hireops-ats")` over Streamable HTTP
  at `127.0.0.1:8001/mcp` (uvicorn), separate from the API. No stdio: the SDK enforces no auth
  there, and every tool refuses to run without a verified caller (tested through the in-memory
  client). Tools take typed arguments (UUIDs, `Literal` stages, `Annotated`/`Field` bounds, the
  nested `ScorecardIn` model), return Pydantic models (structured output with an
  `outputSchema`), and carry `ToolAnnotations` (reads `read_only_hint`; writes
  `idempotent_hint`, `update_stage` `destructive_hint`). A refused call is a `ToolError` whose
  text starts with the reason code. `TransportSecuritySettings` allows only `MCP_ALLOWED_HOSTS`
  (other Host headers get 421).
- **Auth:** `McpTokenVerifier` accepts HS256 JWTs with `aud` = `MCP_RESOURCE_URL`, scope `ats`,
  and either a user id signed with JWT_SECRET (user reloaded per request; inactive or deleted →
  401) or `agent:<name>` signed with MCP_AGENT_SECRET (must differ from JWT_SECRET; agent acts for
  the single MVP agency). `AuthSettings(required_scopes=["ats"], validate_token_resource=True)`
  gives the SDK's 401 with `WWW-Authenticate` and resource metadata, and 403 for a missing scope.
  Phase 4 session tokens have no `aud` and are refused here; MCP tokens are refused as session
  cookies (PyJWT rejects an unexpected `aud`). 14 bad-token cases are tested; removing the
  audience check or the deactivation check makes tests fail (checked).
- **Found while testing:** the SDK ignores unknown top-level tool arguments (no setting to forbid
  them); nested models still forbid unknown fields. Accepted: the approval check binds the
  arguments that matter.
- **Why:** a separate process keeps MCP routes, auth and lifespan out of the API and its
  route-protection test; audience-bound short-lived tokens are what the MCP authorization spec
  asks of a resource server.
- **Alternatives:** mount in the FastAPI app (metadata path at the root, FastAPI dependencies
  don't run inside the mount); stdio (no auth); per-user API keys (long-lived, need revocation).
- **Trade-off:** no OAuth authorization server: the published metadata names the API as issuer,
  but clients that need OAuth discovery (dynamic registration, authorization code flow) can't
  connect; only clients that send a static bearer header can (our agent, MCP Inspector). A user
  MCP token stays valid until it expires (60 minutes) unless the user is deactivated.

### 2026-12-27: Phase 5 — issuing MCP tokens (draft)
- **Decision:** `POST /auth/mcp-token` (any logged-in recruiter or admin; session + CSRF) returns
  a bearer token for the MCP server only: `aud` = `MCP_RESOURCE_URL`, scope `ats`, 60 minutes
  (`MCP_USER_TOKEN_TTL_MINUTES`, at most 8 hours), `Cache-Control: no-store`. Its issue is audited
  (`auth.mcp_token_issued`: user, `jti`, audience, expiry; never the token). The agent mints its
  own 5-minute token with `mint_agent_token(settings, "agent:<name>")`, signed with
  MCP_AGENT_SECRET. Settings refuse an agent secret under 32 characters or equal to JWT_SECRET.
- **Why:** reuses the Phase 4 session and signing key for people, with a separate audience so the
  two token kinds can't stand in for each other; a short lifetime replaces a revocation list.
- **Alternatives:** a deny-list for MCP tokens (a Redis lookup per MCP request); long-lived API
  keys stored hashed (a table and a revocation UI).
- **Trade-off:** logging out doesn't end an issued MCP token; deactivating the user does, at once.

### 2026-12-27: Phase 5 — the agent writes to the ATS only through MCP, after a Slack approval (draft)
- **Decision:** a separate checkpointed graph `ats_write`, one thread per approval
  (`ats_write:<approval id>`): `load_context → await_approval (interrupt) → write_ats →
  record_result`. `propose()` creates the pending `ats_write` approval for one exact tool call
  (one pending write per application), starts the thread and posts the proposal to Slack, showing
  every value that will be written (full note, every scorecard item, the stage change). The Slack
  callback is shared with call approvals (same buttons, linked-user check, row lock); only the
  re-rendered message depends on the action. The `approval.resume` worker routes by action; its
  startup catch-up also resumes decided `ats_write` approvals without an `ats_write.finished`
  entry. `write_ats` calls the MCP tool with the approval id through the SDK client
  (`agent/ats_client.py`, a 5-minute agent token per call). A server refusal (reason code) is
  permanent and recorded (`outcome: refused`); anything else (server down, timeout) raises, the
  thread keeps its place, and the next resume continues from `write_ats`.
- **Why:** the approval comes before the MCP call (SPEC §2), the server checks it again, and a
  crash anywhere is safe: a repeated MCP call for the same approval is a replay, never a second
  write (tested by calling MCP first and then resuming).
- **Checked:** routing a rejected write to `write_ats` anyway makes the rejection test fail, and
  the MCP server still refuses that write (`approval_rejected`): two independent layers. A
  static test allows exactly one approval-status assignment in production code, in the Slack
  callback.
- **Alternatives:** extend `screening_pipeline` (changes the shape of a graph while threads
  wait; Phase 7 sits between); write directly from the worker without MCP (SPEC requires MCP).
- **Trade-off:** the worker needs the MCP server running to apply approved writes; until it is,
  the write waits (catch-up on the next start). The Slack message shows the decision, not
  whether the write later succeeded; `get_application` and the audit log show that.

### 2026-12-27: Phase 5 — a development-only trigger for ATS writes (draft)
- **Decision:** `python -m hireops.cli.ats propose --application <id> --tool <tool> --args
  file.json` validates the arguments with the tool's own model, creates the pending `ats_write`
  approval, starts its thread and posts the proposal to Slack (actor `cli:ats`). If the post
  fails, the approval stays pending and the error names it; `repost --approval <id>` sends it
  (once). Refused when `ENVIRONMENT=production`; synthetic data only.
- **Why:** scorecards come from call transcripts (Phase 7c). Without a trigger the approve →
  MCP write path could only be shown in automated tests, not live with real Slack and Inspector.
- **Alternatives:** tests only (no live demonstration); a recruiter-facing API endpoint for
  proposals (not in SPEC).
- **Trade-off:** one more command to retire or keep as a dev tool once Phase 7c proposes
  scorecards itself.

### 2026-12-27: Phase 5 — testing with MCP Inspector (draft)
- **Decision:** `docs/MCP_SETUP.md` runs the whole path by hand: an MCP token from
  `POST /auth/mcp-token`, Inspector 2.21.0 (pinned) in CLI mode with
  `--header "Authorization: Bearer …"` for reads, a refused write, a replay and an
  `arguments_differ` refusal; proposals via the dev CLI, approved or rejected in Slack; the audit
  trail; the Inspector web UI with the same header. Rehearsed against a throwaway local server
  (temporary agent secret, read-only calls): `tools/list` shows the five tools, `list_jobs`
  returns structured results, and without a token the Inspector attempts OAuth and stops
  (expected: the server has no authorization server). The Inspector created only an empty
  `~/.mcp-inspector/storage` folder; the token is never saved to its catalog, where headers are
  stored as plain text.
- **Why:** SPEC §5's Phase 5 criterion is "tested with MCP Inspector and from the agent"; the
  automated HTTP tests cover the same calls on every PR, and the manual run shows them with a
  real client, real Slack and the real worker.
- **Trade-off:** the token sits on the Inspector's command line (visible in the local process
  list) for up to 60 minutes; acceptable on a developer machine, documented in the guide.

### 2026-12-27: Phase 5 manual run — refused Slack clicks are logged and audited
- **Found:** during the manual run, an "Approve write" click returned 200 (ngrok) but recorded
  nothing: the approval stayed pending and no audit entry mentioned the click. The callback
  answers 200 for every handled click; two branches refused without a decision, and the
  "not found in this message" branch wrote neither a log line nor an audit entry. A first theory
  (an orphaned older copy of the message) was ruled out: the first post failed with
  `invalid_auth`, so only the reposted copy exists.
- **Decision:** every refused click writes `approval.click_refused` (and a warning log line)
  with the reason (`user_not_linked`, `button_value_invalid`, `approval_not_found`,
  `other_agency`, `other_channel`, `other_message`), the clicked channel and message ts, the
  ones stored on the approval, and the approval's action and status. Another agency's approval
  is not echoed. Actor: the linked user, or `slack:<member id>` when the clicker isn't linked.
- **Also verified:** a click on the message an `ats_write` approval points to (as `repost`
  leaves it) is decided and queued; a listener crash is not reported to Slack as 200.
- **Trade-off:** clicks by anyone in the channel can add audit rows; acceptable for one agency's
  private approvals channel.
