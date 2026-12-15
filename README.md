# HireOps Voice

[![CI](https://github.com/cl0ud08/hireops-voice/actions/workflows/ci.yml/badge.svg)](https://github.com/cl0ud08/hireops-voice/actions/workflows/ci.yml)

An AI recruiting agent for recruitment agencies: resume parsing, evidence-based scoring,
recruiter approval in Slack, voice screening calls, ATS scorecards via MCP and interview booking.
Every external action requires explicit recruiter approval. See [`docs/SPEC.md`](docs/SPEC.md).

**Status:** Phase 0 (foundation): API skeleton with `/health`, local infrastructure, migrations, CI.

## Local setup

Requires [uv](https://docs.astral.sh/uv/) and Docker. Run everything from the repo root.

```bash
cp .env.example .env
docker compose -f infra/docker-compose.yml up -d --wait
uv run --project backend alembic -c backend/alembic.ini upgrade head
uv run --project backend pytest backend/tests
uv run --project backend fastapi dev backend/src/hireops/api/main.py   # http://127.0.0.1:8000/health
```

Install the git hooks once with `uv run --project backend pre-commit install`.
