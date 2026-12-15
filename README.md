# HireOps Voice

[![CI](https://github.com/cl0ud08/hireops-voice/actions/workflows/ci.yml/badge.svg)](https://github.com/cl0ud08/hireops-voice/actions/workflows/ci.yml)

An AI recruiting agent for recruitment agencies: resume parsing, evidence-based scoring,
recruiter approval in Slack, voice screening calls, ATS scorecards via MCP and interview booking.
Every external action requires explicit recruiter approval. See [`docs/SPEC.md`](docs/SPEC.md).

**Status:** Phase 1 (intake and parsing). Jobs and resume uploads go through the API to storage
and a RabbitMQ `resume.parse` worker, which extracts a structured `CandidateProfile` with an LLM and
stores it with a 1536-dimension embedding. Failures are retried, then dead-lettered. Development
uses the Gemini free tier with synthetic data only.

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

### Parse resumes locally

Put a Gemini API key from Google AI Studio in `GEMINI_API_KEY` in `.env` (free tier: synthetic
data only; Google may use free-tier inputs and outputs). Then, in separate terminals:

```bash
uv run --project backend python backend/scripts/generate_synthetic_data.py --out data --seed 42
uv run --project backend fastapi dev backend/src/hireops/api/main.py
uv run --project backend python -m hireops.workers.resume_parse

curl -s -X POST localhost:8000/jobs -H 'content-type: application/json' -d @data/jds/jd_01_backend_python.json
curl -s -X POST localhost:8000/jobs/<job id>/applications -F file=@data/resumes/resume_01.pdf
```

Failed resumes end up in the `resume.parse.dlq` queue (RabbitMQ UI: http://127.0.0.1:15672).

### Parse a batch and measure accuracy

With the API and worker running, upload the generated resumes and wait until the worker has
processed them, then compare the extracted profiles with the generator's manifest:

```bash
uv run --project backend python backend/scripts/run_parse_batch.py --first 1 --last 1    # one first
uv run --project backend python backend/scripts/run_parse_batch.py --first 2 --last 30
uv run --project backend python backend/scripts/parse_accuracy_report.py --worker-log worker.log
```

`run_parse_batch.py` creates one job per JD and records which upload came from which manifest
entry in `data/parse_batch.json` (delete it to start a new batch). `parse_accuracy_report.py`
prints a Markdown report: outcomes, cost, latency, per-field accuracy and a hallucination check
(`--out FILE` to save it; `--worker-log` adds retries and embedding latency from the worker's
output). Results are kept in [`evals/results/`](evals/results/).
