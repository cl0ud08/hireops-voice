# Scoring eval: gemini-3.5-flash-lite (2026-12-16)

- Provider `gemini`, model `gemini-3.5-flash-lite`, prompts `scoring-v1`
- Pairs: 30 scored, 0 failed, of 30 labeled by the developer (labels 1-5; relevant = 4 or 5)
- Data: synthetic resumes and JDs only (generator seed 42). Free tier: nothing was billed; costs are what the paid tier would charge.

## Ranking quality

Mean precision@5: **0.32** **(indicative only: fewer than 15 labeled pairs per JD)**

Spearman rank correlation, pooled: **0.59**

| JD | labeled | relevant labeled | precision@k | k | Spearman |
|---|---|---|---|---|---|
| jd_01_backend_python | 6 | 1 | 0.20 | 5 | 0.68 |
| jd_02_data_analyst | 6 | 3 | 0.60 | 5 | 0.61 |
| jd_03_devops | 6 | 2 | 0.40 | 5 | 0.48 |
| jd_04_frontend_react | 6 | 0 | 0.00 | 5 | 0.51 |
| jd_05_customer_success | 6 | 2 | 0.40 | 5 | 0.68 |

## Latency

Per candidate (sum of its scoring calls): p50 2864 ms, p95 7254 ms

| Call | n | p50 ms | p95 ms |
|---|---|---|---|
| `application.score.requirements` | 5 | 2680 | 2999 |
| `application.score.verdicts` | 30 | 2864 | 7254 |

## Estimated paid-tier cost per candidate

| Part | USD |
|---|---|
| Scoring (incl. share of the JD's requirement extraction) | 0.001262 |
| Parsing (Phase 1 measurement) | 0.001120 |
| **Total** | **0.002382** |

Whole run: 0.0379 USD, 15724 input and 13259 output tokens (output includes thinking).

## Evidence quotes

- Quotes proposed: 131; not verbatim on first pass: 0
- Requirements sent for the one repair round: 0
- Invalid quotes dropped: 0; met/partial verdicts rejected for lack of evidence: 0
- Verdicts: met 109, not_met 164, partial 9
- Every stored quote appears verbatim in the resume text (validated in code).

## LLM scorer vs keyword baseline

Keyword baseline (no LLM): 1 per must-have found in a work-experience bullet, 0.5 if only in skills or profile, 0 if missing; same weights as the LLM scorer (evals/baseline.py). Same 30 pairs, same labels. Precision@5 is indicative only.

| JD | LLM precision@k | keyword baseline precision@k | LLM Spearman | keyword baseline Spearman |
|---|---|---|---|---|
| jd_01_backend_python | 0.20 | 0.20 | 0.68 | 0.56 |
| jd_02_data_analyst | 0.60 | 0.60 | 0.61 | 0.30 |
| jd_03_devops | 0.40 | 0.40 | 0.48 | 0.52 |
| jd_04_frontend_react | 0.00 | 0.00 | 0.51 | 0.36 |
| jd_05_customer_success | 0.40 | 0.40 | 0.68 | 0.84 |
| **mean / pooled** | **0.32** | **0.32** | **0.59** | **0.45** |

## Top 5 disagreements with the developer's labels

Label mapped to the 0-100 score scale (1 -> 0, 2 -> 25, 3 -> 50, 4 -> 75, 5 -> 100); gap = LLM score - mapped label, largest |gap| first.

| Pair | label | LLM score | keyword baseline | gap | LLM summary |
|---|---|---|---|---|---|
| jd_03_devops__resume_03 | 1 | 78.6 | 39.3 | +78.6 | 5/5 must-haves met; 1/4 nice-haves met. |
| jd_04_frontend_react__resume_09 | 1 | 66.7 | 50.0 | +66.7 | 5/7 must-haves met; 2/4 nice-haves met. Missing must-haves: HTML, CSS. |
| jd_04_frontend_react__resume_04 | 1 | 55.6 | 57.1 | +55.6 | 3/7 must-haves met (2 partial); 2/4 nice-haves met. Missing must-haves: performance, clean component design. |
| jd_02_data_analyst__resume_11 | 4 | 28.6 | 7.1 | -46.4 | 2/5 must-haves met; 0/4 nice-haves met. Missing must-haves: Excel, Power BI, Statistics. |
| jd_05_customer_success__resume_10 | 3 | 92.9 | 39.3 | +42.9 | 5/5 must-haves met; 3/4 nice-haves met. |
