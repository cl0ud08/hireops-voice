# Claude Code prompts, phase by phase

If any prompt conflicts with docs/SPEC.md, SPEC.md wins. Flag the conflict instead of guessing.

Workflow for every phase:
1. `/clear`, then Shift+Tab into Plan mode.
2. Write your own 3–5 line plan first, then paste the prompt and compare it with Claude's plan.
3. Approve, then build in small steps. Read every diff.
4. Run the app and tests yourself. Break something on purpose and check it fails cleanly.
5. Ask: "Explain the 3 most important design decisions and the alternatives." Write them in DECISIONS.md in your own words.
6. Commit and push.

---

## Slice 1 — Screening MVP

### Phase 0: Foundation
Read CLAUDE.md and docs/SPEC.md. Implement Phase 0 only, exactly as specified in SPEC §5.
- uv project in backend/ with ruff, pytest, pre-commit; a root .gitignore covering .env, secrets, resumes,
  recordings, generated data (data/), and build artifacts
- infra/docker-compose.yml with Postgres 16 + pgvector, Redis, RabbitMQ, each with a healthcheck.
  No Langfuse container (we use Langfuse Cloud; just add its keys to config/.env.example)
- FastAPI app with /health returning 200 plus per-dependency status, or 503 naming the failed dependency
- pydantic-settings config and .env.example
- Alembic with a minimal baseline migration that only enables the vector extension, plus a test running
  upgrade head and downgrade base
- GitHub Actions on pull requests: ruff check, ruff format --check, pytest with service containers
Check current docs for any tool you configure. Plan first, then build. Move working commands to
"Implemented" in CLAUDE.md at the end.

### Phase 1: Intake & parsing
Implement Phase 1 from SPEC. Write a generator script for 30 synthetic resumes (PDF, varied formats,
Indian candidates) and 5 JDs into data/ (git-ignored). Add tables agencies, jobs, candidates, applications
and audit_log in one reversible migration, with a single seeded agency. Build the upload endpoint, the
RabbitMQ publisher and the resume.parse worker: PDF text → structured CandidateProfile via core/llm.py →
save + embedding (text-embedding-3-small, 1536). Add retries with backoff, a dead-letter queue, and tests
with mocked LLM/embedding calls.

### Phase 2: Scoring agent + evals
Implement Phase 2. Build the LangGraph scoring: extract requirements from the JD, then score each one with
verbatim evidence quotes, and validate that every quote exists in the resume text. Build evals/: a labeling
CLI where I rate pairs 1–5 myself (don't generate labels), deterministic eval tests that run in CI on every
PR, and an LLM eval runner triggered manually or by a scheduled workflow. Reports go to evals/results/ with
precision@5, rank correlation, latency and cost per candidate.

### Phase 3: Slack approval
Implement Phase 3. Add the approvals table. Use LangGraph interrupt() with the Postgres checkpointer. Post
the shortlist to Slack with Approve/Reject buttons via Bolt, verify Slack signatures, and resume the graph
from the callback. Test that a run waiting for approval survives a server restart. Then help me deploy a
Slice 1 demo and write a README with the eval table.

## Slice 2 — Platform

### Phase 4: Auth & roles
First confirm the open auth decisions in SPEC §6 with me. Then add the users table, login, protected
endpoints, role checks, and audit entries for approvals and writes. Test rejection of unauthenticated
and wrong-role requests.

### Phase 5: MCP ATS server
Implement Phase 5. Add the scorecards table. Build mcp_ats/ with the mcp SDK's MCPServer (formerly FastMCP) exposing list_jobs, get_application,
update_stage, add_scorecard and add_note, with typed inputs, validation and audit logging. The agent calls
it only after recruiter approval for writes. Show me how to test it with MCP Inspector.

### Phase 6: Dashboard
Implement Phase 6 in web/: Next.js App Router, TypeScript, Tailwind. Login, pipeline board, candidate detail
(profile, evidence, approvals) and metrics, all behind auth.

## Slice 3 — Voice & scheduling

### Phase 7a: Voice bot in the browser
Check current Pipecat docs first. Build a Pipecat bot with WebRTC transport, VAD, STT, our LLM wrapper and
TTS. It runs the job's screening questions, tracks answers, supports barge-in, and detects "talk to a human".
Log per-turn latency.

### Phase 7b: Exotel phone calls
First check whether Pipecat currently supports Exotel. Report back before building. Then add the calls table
and a telephony interface with an Exotel implementation, and trigger outbound calls only after recruiter approval.

### Phase 7c: Consent, scorecard, Hinglish
Recording stays off until the candidate gives explicit consent. Store consent status, timestamp, method and an
audit entry. Then call.postprocess turns the transcript into a Scorecard, requests recruiter approval, and
writes it via MCP. Add Hinglish mode. Run 20 scripted test calls reporting p50/p95 latency, interruption
handling success and cost per call.

### Phase 8: Scheduling & WhatsApp
Add the interviews table, Google Calendar OAuth, free/busy lookup, 3 proposed slots, booking after approval,
and a WhatsApp template confirmation after approval. Add an end-to-end test with external APIs mocked.

### Phase 9: Ship
Production deploy on AWS (EC2 + Docker Compose, S3, HTTPS, env secrets, DB backups), Langfuse Cloud tracing,
README (Mermaid architecture, eval table, trade-offs), docs/REPORT.md as a client deployment case study
(I fill in real numbers), and the compliance review checklist from SPEC §4.
