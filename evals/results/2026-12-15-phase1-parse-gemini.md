# Phase 1 parse run: Gemini free tier, 30 synthetic resumes (2026-12-15)

The first real run of the Phase 1 pipeline (step 12): upload, storage, RabbitMQ, the
`resume.parse` worker, `CandidateProfile` extraction, embedding. All data is synthetic.

## Setup

- **Code:** branch `phase-1-intake` at commit `fc05e97` (Gemini providers added; worker unchanged since).
- **Data:** `generate_synthetic_data.py --seed 42`: 30 resumes, 5 JDs, 4 layouts
  (classic 8, two_column 8, table 7, minimal 7); each resume uploaded to the job for its role.
- **LLM:** `gemini-3.5-flash-lite`, thinking level low, structured output via `generate_content`.
- **Embeddings:** `gemini-embedding-001`, 1536 dimensions, `SEMANTIC_SIMILARITY`, normalized in code.
- **Worker:** prefetch 1; retry delays 10 s and 60 s (3 attempts), then dead-letter queue.
- **Billing:** Gemini free tier. Only synthetic data went through it (Google may use free-tier
  inputs and outputs).
- **Rate limits:** free-tier limits are shown only in AI Studio and were not recorded for this run.

## Results

Scored against the corrected manifest (see the next section), which records what each PDF prints.
Produced by `backend/scripts/parse_accuracy_report.py`.

### Outcomes

- Uploaded: 30; stages: {'parsed': 30}
- `resume.parse_failed` audit entries: 0
- Retries: 1 (429 rate limits: 1)

### Cost

Free tier: billed $0. Figures are `estimated_paid_tier_cost_usd` (paid list prices).

- Total $0.0337; per resume mean $0.00112, max $0.00149
- LLM tokens per resume: mean 362 in, 397 out (output includes thinking)
- Embedding tokens: 4677 (estimated from characters; not reported by the provider)
- Models: `gemini-3.5-flash-lite`, `gemini-embedding-001`

### Latency (successful calls, ms)

| Call | n | p50 | p95 | max |
|---|---|---|---|---|
| LLM profile extraction | 30 | 1776 | 3940 | 5157 |
| Embedding | 30 | 555 | 744 | 820 |

### Embeddings

- Dimensions [1536]; models ['gemini-embedding-001']; L2 norm 1.0000 to 1.0000

### Per-field accuracy against the manifest (30 parsed resumes)

Case- and whitespace-insensitive; punctuation must match.

| Field | Correct | % |
|---|---|---|
| name | 30/30 | 100.0 |
| email | 30/30 | 100.0 |
| location | 30/30 | 100.0 |
| current_title | 30/30 | 100.0 |
| summary | 30/30 | 100.0 |
| phone (as written) | 30/30 | 100.0 |
| total_experience_years | 30/30 | 100.0 |
| skills | 30/30 | 100.0 |
| languages | 30/30 | 100.0 |
| experience: role count | 30/30 | 100.0 |
| experience: company | 64/64 | 100.0 |
| experience: title | 64/64 | 100.0 |
| experience: dates | 64/64 | 100.0 |
| experience: highlights | 64/64 | 100.0 |
| education | 30/30 | 100.0 |
| certifications (none printed) | 30/30 | 100.0 |

### Hallucination check

Every extracted value is searched for in the text extracted from the same PDF (case- and whitespace-insensitive; phone by digits).

- Values not found in the resume text: 0

## Manifest issues found by this run

Scored against the manifest as it was during the run, two fields looked wrong:

| Field | Correct (original manifest) | Correct (corrected manifest) |
|---|---|---|
| summary | 23/30 (76.7%) | 30/30 (100%) |
| experience: highlights | 49/64 (76.6%) | 64/64 (100%) |

Both gaps were errors in the generator's manifest (the answer key), not extraction errors:

1. **No summary in the table layout.** The table layout never prints a summary, but the manifest
   recorded one for every resume. For all 7 table resumes the model correctly returned no summary,
   which the original manifest counted as a miss.
2. **Full stops on highlights in the minimal layout.** The minimal layout prints each role's
   highlights as sentences ending in a full stop; the manifest recorded them without. The model
   copied the printed text, full stops included. Ignoring trailing full stops, all 64 matched.

**Fix:** the generator now builds the manifest with the same helpers the renderers use: `summary`
is null for the table layout, and highlights carry the layout's punctuation. The PDFs are
byte-identical for the same seed, so this run's inputs are unchanged. `test_generator.py` now
checks that every manifest value appears in each PDF as written, using the worker's own text
extraction.

## Hallucination check

For every parsed resume, each extracted value (name, email, phone by digits, location, title,
summary, skills, languages, certifications, companies, titles, highlights, dates, degrees,
institutions, education years) was searched for in the text extracted from the same PDF
(case- and whitespace-insensitive). **0 values were missing**: nothing was invented. The model
also returned no certifications, and none are printed.

## Reproduce

With the API and worker running (README, "Parse resumes locally"):

```bash
uv run --project backend python backend/scripts/generate_synthetic_data.py --out data --seed 42
uv run --project backend python backend/scripts/run_parse_batch.py --first 1 --last 30
uv run --project backend python backend/scripts/parse_accuracy_report.py --worker-log worker.log
```

Latency varies with free-tier load, and the 429 count depends on the project's rate limits.
