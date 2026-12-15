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
