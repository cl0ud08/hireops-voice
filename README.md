# HireOps Voice

[![CI](https://github.com/cl0ud08/hireops-voice/actions/workflows/ci.yml/badge.svg)](https://github.com/cl0ud08/hireops-voice/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

HireOps Voice is an AI recruiting agent for staffing agencies. It is designed to take a candidate from
resume to booked interview: read the resume, score it against the job, run a voice screening call and
schedule the interview. **Every step that reaches a candidate needs a recruiter's approval first.**

> **Status:** the screening stage (parsing, scoring and Slack approval) is built and tested.
> The platform and voice stages are in development.

## Features

| Stage | Feature | Status |
|---|---|---|
| **1. Screening** | Parse PDF resumes into structured profiles | ✅ Built |
| | Score candidates per requirement, quoting the resume as evidence | ✅ Built |
| | Approve or reject the shortlist in Slack | ✅ Built |
| | Recover from crashes without losing or repeating a decision | ✅ Built |
| **2. Platform** | Recruiter login and roles | ✅ Built |
| | MCP server for the applicant tracking system; every write approved in Slack first | ✅ Built |
| | Recruiter dashboard (Next.js) | 🚧 Planned |
| **3. Voice** | AI screening calls (Pipecat, Exotel) | 🚧 Planned |
| | Interview booking and WhatsApp confirmation | 🚧 Planned |
| | AWS deployment | 🚧 Planned |

## Architecture

```mermaid
flowchart LR
    R([Recruiter]) -->|job + resumes| API[FastAPI]
    API --> MQ{{RabbitMQ}}
    MQ --> P[Parse worker]
    P --> S[Score worker]
    P & S --> LLM[LLM wrapper]
    P & S --> DB[(Postgres + pgvector)]
    API -->|shortlist| G[LangGraph<br/>waits for approval]
    G --> DB
    API <-->|signed clicks| SL[Slack]
    API -->|decision| MQ
    MQ --> W[Resume worker]
    W --> G
    W --> AW[ATS write graph]
    AW -->|approved call + bearer token| MCP[MCP ATS server]
    MCP -->|checks the approval again| DB
    W -.-> V[Voice screening call]
    V -.->|scorecard proposal| AW
    V -.-> B[Calendar + WhatsApp]
    classDef planned stroke-dasharray: 5 5,color:#888
    class V,B planned
```

Solid lines are built and dashed lines are planned.

1. A recruiter creates a job and uploads PDF resumes.
2. Workers parse each resume and score it against every requirement in the job.
3. The recruiter requests a shortlist, which is posted to Slack.
4. A LangGraph workflow pauses for each candidate until the recruiter approves or rejects.
5. A proposed ATS write (scorecard, note or stage change) is posted to Slack in full. After
   approval, the agent makes exactly that call on the MCP ATS server, which checks the approval
   again, uses it once, and audits the write. Clients authenticate with short-lived tokens
   issued for the MCP server only.
6. *Planned:* an approved candidate gets a voice screening call, then an interview slot.

## Why approval is hard to get right

- **It must survive a crash.** A recruiter may take hours to respond, so workflow state is saved in
  Postgres at every step.
- **It must apply once.** Row locks and repeatable steps stop a double click or a redelivered message
  from acting twice.
- **It must be trusted.** Slack requests are signature-verified, only listed users can approve, and the
  workflow reads the decision from the database, not from the message.
- **It must be traceable.** Each decision and its audit entry are saved in the same transaction.

The code is in [`agent/pipeline.py`](backend/src/hireops/agent/pipeline.py) and
[`api/slack.py`](backend/src/hireops/api/slack.py). The crash test is in
[`test_approval_restart.py`](backend/tests/test_approval_restart.py).

## Results

Measured on **synthetic data** with Gemini's free tier.

| Test | Result |
|---|---|
| Resume parsing | 30 of 30 PDFs parsed, all fields correct |
| Ranking against my own labels (30 pairs) | Spearman **0.79**, keyword baseline 0.72 |
| Precision@5 | 0.36, the same as the baseline |
| Evidence quotes found word for word in the resume | 131 of 131 |
| Estimated cost per candidate | about $0.0024 |
| Median latency | parsing 1.8 s, scoring 2.9 s |
| Crash recovery | API and worker force-killed with 3 approvals waiting; each decision applied exactly once |

The keyword baseline did better on 2 of the 5 jobs. Full reports:
[parsing](evals/results/2026-12-15-phase1-parse-gemini.md) ·
[scoring](evals/results/2026-12-16-scoring-gemini-3.5-flash-lite.md)

## Tech stack

| Area | Technology |
|---|---|
| Backend | Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2.0 (async), Alembic |
| Agent | LangGraph with a Postgres checkpointer |
| MCP | Official `mcp` Python SDK 2.x (`MCPServer`), Streamable HTTP, bearer-token auth |
| Data and jobs | PostgreSQL 16, pgvector, RabbitMQ, Redis |
| LLM | Gemini in development; Anthropic and OpenAI supported but not yet evaluated |
| Quality | pytest, recorded LLM evals, ruff, GitHub Actions |
| Planned | Pipecat, Exotel, Next.js, Google Calendar, WhatsApp Cloud API, AWS |

## Run it locally

You need Docker and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/cl0ud08/hireops-voice.git
cd hireops-voice
cp .env.example .env
docker compose -f infra/docker-compose.yml up -d --wait
uv run --project backend alembic -c backend/alembic.ini upgrade head
```

Run the tests:

```bash
uv run --project backend pytest backend/tests
uv run --project backend pytest -c backend/pyproject.toml evals/tests
```

### Process a resume

Add a Gemini key as `GEMINI_API_KEY` in `.env`. Use synthetic data only, because Google may use
free-tier inputs. Generate the data, then run the API and both workers in separate terminals:

```bash
uv run --project backend python backend/scripts/generate_synthetic_data.py --out data --seed 42

uv run --project backend fastapi dev backend/src/hireops/api/main.py
uv run --project backend python -m hireops.workers.resume_parse
uv run --project backend python -m hireops.workers.application_score
```

Create a job and upload a resume, using the job ID from the first response:

```bash
curl -X POST localhost:8000/jobs -H 'content-type: application/json' -d @data/jds/jd_01_backend_python.json
curl -X POST localhost:8000/jobs/<job_id>/applications -F file=@data/resumes/resume_01.pdf
```

### Approve in Slack

Set up the Slack app with [`docs/SLACK_SETUP.md`](docs/SLACK_SETUP.md), then:

```bash
uv run --project backend python -m hireops.workers.approval_resume
ngrok http 8000
curl -X POST "http://localhost:8000/jobs/<job_id>/shortlist?k=5"
```

## Project structure

```text
backend/
  src/hireops/
    agent/          LangGraph workflows
    api/            FastAPI endpoints and Slack callbacks
    core/           LLM wrapper, parsing and scoring
    db/             models and audit log
    workers/        RabbitMQ consumers
  migrations/       database schema
  tests/            unit, integration and crash tests
evals/              scoring evaluation and baseline
docs/               specification, decisions and Slack setup
infra/              Docker Compose
```

## Limitations

- Tested on synthetic resumes only; real ones will be harder to parse.
- The evaluation set is small and labelled by one person.
- The API has no login yet. Only Slack approvals are protected.
- It is built for one agency, and is not deployed.
- Candidate consent and Indian privacy and telecom rules must be reviewed before real use.

More detail: [specification](docs/SPEC.md) · [design decisions](docs/DECISIONS.md)

## License

[MIT](LICENSE) © 2026 Harshit Gupta
