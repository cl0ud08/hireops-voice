# HireOps Voice

> 🎥 **Demo:** _Loom link coming soon_ <!-- LOOM_URL: replace this line with the Loom link -->

[![CI](https://github.com/cl0ud08/hireops-voice/actions/workflows/ci.yml/badge.svg)](https://github.com/cl0ud08/hireops-voice/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Recruiters at an agency spend most of their day reading resumes and making first-round phone
screens. HireOps is an AI recruiting agent that takes that work on while keeping the recruiter in
charge. It reads each resume into a structured profile. It scores the candidate against every
requirement in the job, quoting the exact line in the resume that backs each verdict. Then it posts
a shortlist to Slack, where a recruiter approves or rejects each next step. **Nothing reaches a
candidate without a recruiter's click.** This first slice (parse → score → Slack approval) is
built and tested. Voice screening calls, ATS scorecards over MCP, interview booking and WhatsApp
confirmations are planned (see [Roadmap](#roadmap)).

## How it works

```mermaid
flowchart LR
    R([Recruiter]) -->|POST /jobs<br/>POST /jobs/:id/applications| API[FastAPI]
    API -->|PDF| FS[(Storage<br/>local disk; S3 later)]
    API -->|resume.parse| MQ{{RabbitMQ}}
    MQ --> P[resume.parse worker<br/>PDF text → CandidateProfile<br/>+ 1536-d embedding]
    P -->|application.score| MQ
    MQ --> S[application.score worker<br/>LangGraph: requirements →<br/>verdicts with verbatim quotes]
    P & S --> DB[(Postgres 16 + pgvector<br/>system of record, audit_log,<br/>LangGraph checkpoints)]
    P & S --> LLM[core/llm.py<br/>Gemini dev · Anthropic / OpenAI<br/>traced, cost + latency logged]

    R -->|POST /jobs/:id/shortlist?k=5| API
    API -->|start one thread per candidate| G[screening_pipeline<br/>request_approval → interrupt]
    G --> DB
    API -->|Approve / Reject buttons| SL[Slack]
    SL -->|signed click<br/>POST /slack/events| API
    API -->|save decision, approval.resume| MQ
    MQ --> W[approval.resume worker<br/>resumes the checkpointed thread]
    W --> DB

    W -.->|planned| V[Voice screening call<br/>Pipecat + Exotel]
    V -.-> M[Scorecard → ATS via MCP]
    M -.-> B[Calendar booking<br/>+ WhatsApp]

    classDef planned stroke-dasharray: 5 5,color:#888
    class V,M,B planned
```

Solid lines are built; dashed boxes are planned. Each planned step will wait for its own
recruiter approval, as the call step does today. Redis holds a lock so two shortlist requests
for the same job can't both post. Design choices and their alternatives are in
[`docs/DECISIONS.md`](docs/DECISIONS.md).

## Results

All numbers come from runs on **synthetic data** (generator seed 42) with the **Gemini free tier**
(`gemini-3.5-flash-lite`, `gemini-embedding-001`). Full reports:
[parsing](evals/results/2026-12-15-phase1-parse-gemini.md) ·
[scoring](evals/results/2026-12-16-scoring-gemini-3.5-flash-lite.md).

| What | Result |
|---|---|
| Resume parsing, 30 synthetic PDFs in 4 layouts | 30/30 parsed; **100% correct on every field** (name, contact, skills, 64/64 roles with company, title, dates and highlights, education) |
| Hallucination check on parsing | **0** extracted values missing from the resume text |
| Scoring vs the developer's labels (30 resume–JD pairs) | Spearman rank correlation **0.79**; keyword baseline **0.72** |
| Precision@5 (indicative only: 6 labeled pairs per JD) | **0.36**, the same as the keyword baseline (0.36) |
| Evidence quotes | **131/131** verbatim in the resume on the first pass; 0 repaired, 0 dropped |
| Estimated cost per candidate (paid-tier list prices) | **~$0.0024** (parsing $0.0011 + scoring $0.0013); the free tier billed $0 |
| Latency per candidate | parsing p50 1.8 s / p95 3.9 s; scoring p50 2.9 s / p95 7.3 s |
| Crash recovery | API and worker **SIGKILLed** while 3 approvals wait, restarted, clicks applied **exactly once**, checked through `audit_log` counts |

### LLM scorer vs keyword baseline, per job

The keyword baseline uses no LLM: 1 point per must-have found in a work-experience bullet,
0.5 if it appears only in skills or the profile ([`evals/baseline.py`](evals/baseline.py)). It is
scored on the same 30 pairs with the same labels and weights.

| Job | LLM Spearman | Baseline Spearman | LLM P@5 | Baseline P@5 |
|---|---|---|---|---|
| Backend (Python) | **0.68** | 0.56 | 0.20 | 0.20 |
| Data analyst | **0.71** | 0.61 | 0.40 | 0.40 |
| DevOps | 0.63 | **0.68** | 0.60 | 0.60 |
| Frontend (React) | **0.90** | 0.75 | 0.20 | 0.20 |
| Customer success | 0.68 | **0.84** | 0.40 | 0.40 |
| **Pooled / mean** | **0.79** | 0.72 | 0.36 | 0.36 |

How to read this: the LLM ranks candidates more in line with the labels overall and on 3 of 5
jobs. **The keyword baseline wins on DevOps and Customer success.** Precision@5 can't separate
the two: each job has only 6 labeled pairs and 1–3 relevant ones. The LLM's biggest
disagreements are over-scoring candidates the developer rated 3/5 (details in the scoring report).
What the LLM adds over keywords is a quoted, checkable reason for every verdict.

### Crash recovery

[`test_approval_restart.py`](backend/tests/test_approval_restart.py) starts the API and the
`approval.resume` worker as real processes and leaves three candidates waiting for approval. It
then kills both with `SIGKILL` (no shutdown hooks, like a crash), starts fresh processes and sends
signed Slack clicks. Every decision is applied once, and the `audit_log` counts prove there were
no duplicates. A second test clicks while the worker is down and starts it afterwards. The same
check was done by hand against a real Slack workspace (3 decisions, 3 applied, no duplicates).

## Quickstart

Requires [uv](https://docs.astral.sh/uv/) and Docker. Run everything from the repo root.

```bash
cp .env.example .env
docker compose -f infra/docker-compose.yml up -d --wait       # Postgres+pgvector, Redis, RabbitMQ
uv run --project backend alembic -c backend/alembic.ini upgrade head
uv run --project backend pytest backend/tests                 # needs the compose services
uv run --project backend pytest -c backend/pyproject.toml evals/tests   # deterministic evals, no keys
```

### Run the pipeline on synthetic resumes

Put a Gemini API key from Google AI Studio in `GEMINI_API_KEY` in `.env`. It is free tier, so use
**synthetic data only**: Google may use free-tier inputs and outputs, and the app refuses Gemini
when `ENVIRONMENT=production`. Then, in separate terminals:

```bash
uv run --project backend python backend/scripts/generate_synthetic_data.py --out data --seed 42
uv run --project backend fastapi dev backend/src/hireops/api/main.py    # http://127.0.0.1:8000/health
uv run --project backend python -m hireops.workers.resume_parse
uv run --project backend python -m hireops.workers.application_score

curl -s -X POST localhost:8000/jobs -H 'content-type: application/json' -d @data/jds/jd_01_backend_python.json
curl -s -X POST localhost:8000/jobs/<job_id>/applications -F file=@data/resumes/resume_01.pdf
```

To upload all 30 and measure parsing accuracy against the generator's manifest:

```bash
uv run --project backend python backend/scripts/run_parse_batch.py --first 1 --last 30
uv run --project backend python backend/scripts/parse_accuracy_report.py --worker-log worker.log
```

`--worker-log` is optional: pass the parse worker's saved output to add retry counts.
Failed jobs are retried, then sent to a dead-letter queue (RabbitMQ UI: http://127.0.0.1:15672).

### Approve in Slack

Follow [`docs/SLACK_SETUP.md`](docs/SLACK_SETUP.md) (Slack app from a manifest, ngrok, four `.env`
values). Then:

```bash
uv run --project backend python -m hireops.workers.approval_resume
ngrok http 8000
curl -s -X POST "http://localhost:8000/jobs/<job_id>/shortlist?k=5"
```

### Re-run the scoring eval

```bash
uv run --project backend python -m evals.label                  # label pairs 1–5 yourself
uv run --project backend python -m evals.run --suite scoring    # live, Gemini free tier
uv run --project backend python -m evals.run --suite scoring --replay   # from committed fixtures
```

## Tech stack

| Area | In use |
|---|---|
| Backend | Python 3.12, `uv`, FastAPI, Pydantic v2, SQLAlchemy 2.0 async, Alembic |
| Data | Postgres 16 + pgvector (system of record, embeddings, LangGraph checkpoints) |
| Jobs and coordination | RabbitMQ (aio-pika) with retries and dead-letter queues; Redis locks |
| Agent | LangGraph: `interrupt()` for approvals, Postgres checkpointer |
| LLM | One wrapper (`core/llm.py`) with structured Pydantic output, cost and latency logging, and Langfuse tracing when configured. Gemini free tier in development; Anthropic (primary) and OpenAI implemented for production but not yet evaluated |
| Approvals | Slack Bolt, signature-verified callbacks, approver allow-list |
| Quality | pytest against real services, deterministic evals replaying recorded LLM fixtures, ruff, pre-commit, GitHub Actions |
| Planned | Pipecat + Exotel (voice), MCP ATS server (FastMCP), auth and roles, Next.js dashboard, Google Calendar, WhatsApp Cloud API, AWS (EC2 + S3) |

## Limitations

- **Synthetic data only.** Every resume and job is generated. Real resumes are messier (scans,
  odd layouts, multiple languages), and the 100% parsing figure should not be expected on them.
- **Small eval set, labeled by one person.** 30 pairs, 6 per job; the target in the spec is 100.
  Precision@5 is indicative only, and the LLM-vs-baseline gap needs more pairs to be confirmed.
- **Free-tier Gemini.** The numbers above come from `gemini-3.5-flash-lite`, not the Anthropic or
  OpenAI models planned for production. Costs are estimates at paid list prices, and latency
  depends on free-tier load.
- **Single agency.** Tables carry `agency_id`, but onboarding, billing and multi-tenant isolation
  are out of scope.
- **No authentication yet.** API endpoints are open; recruiter accounts and roles come in Phase 4.
  Only Slack approvals are protected (signed requests plus an approver allow-list).
- **Not deployed yet.** Runs locally with Docker Compose; the AWS deploy is planned for Phase 9.
- **No compliance review yet.** Candidate consent, data retention and Indian privacy (DPDP Act
  2023) and telecom (TRAI) rules must be reviewed before any real use (SPEC §4).

## Roadmap

1. **Slice 1, screening MVP:** intake and parsing, scoring with evals, Slack approval. **Done.**
2. **Slice 2, platform:** auth and roles, MCP ATS server, Next.js dashboard.
3. **Slice 3, voice and scheduling:** Pipecat voice screening (browser, then Exotel phone calls),
   recording only after consent, scorecards, Google Calendar booking, WhatsApp confirmation, AWS deploy.

Specification: [`docs/SPEC.md`](docs/SPEC.md) · Decisions: [`docs/DECISIONS.md`](docs/DECISIONS.md)

## License

[MIT](LICENSE) © 2026 Harshit Gupta
