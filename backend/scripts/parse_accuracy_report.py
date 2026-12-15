"""Report on a parse batch: outcomes, cost, latency, per-field accuracy, hallucination check.

Compares each parsed CandidateProfile with the generator's manifest (which records what each
PDF prints) and checks every extracted value against the resume's own extracted text. Reads
the database in DATABASE_URL (.env) and the state file written by run_parse_batch.py.

    uv run --project backend python backend/scripts/parse_accuracy_report.py --data data \\
        --worker-log worker.log --out report.md

--worker-log (the worker's output) adds retry counts and embedding latency, which the audit
log does not record. Output is Markdown; it contains no resume text and no secrets.
"""

import argparse
import asyncio
import json
import re
import statistics
from collections import defaultdict
from pathlib import Path

import asyncpg
from sqlalchemy.engine import make_url

from hireops.core.config import get_settings
from hireops.core.llm import COST_LABEL, FREE_TIER_COST_LABEL


def asyncpg_dsn(database_url: str) -> str:
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


def norm(value: object) -> str:
    """Case- and whitespace-insensitive form, for comparisons and searching resume text."""
    return re.sub(r"\s+", " ", str(value)).strip().lower()


def digits(value: object) -> str:
    return re.sub(r"\D", "", str(value or ""))


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


async def load(state: dict) -> dict:
    ids = [u["application_id"] for u in state["uploads"]]
    candidates = [u["candidate_id"] for u in state["uploads"]]
    db = await asyncpg.connect(asyncpg_dsn(get_settings().database_url))
    try:
        return {
            "stages": await db.fetch(
                "SELECT stage, count(*) AS n FROM applications WHERE id = ANY($1::uuid[])"
                " GROUP BY stage",
                ids,
            ),
            "parsed": await db.fetch(
                "SELECT payload FROM audit_log WHERE action = 'resume.parsed'"
                " AND payload->>'application_id' = ANY($1::text[]) ORDER BY id",
                ids,
            ),
            "failed": await db.fetch(
                "SELECT payload FROM audit_log WHERE action = 'resume.parse_failed'"
                " AND payload->>'application_id' = ANY($1::text[])",
                ids,
            ),
            "candidates": await db.fetch(
                "SELECT id::text, resume_text, profile, embedding_model,"
                " vector_dims(embedding) AS dims, vector_norm(embedding) AS norm"
                " FROM candidates WHERE id = ANY($1::uuid[]) AND profile IS NOT NULL",
                candidates,
            ),
        }
    finally:
        await db.close()


class Accuracy:
    def __init__(self) -> None:
        self.score: dict[str, list[bool]] = defaultdict(list)
        self.misses: dict[str, list[str]] = defaultdict(list)

    def check(self, field: str, ok: bool, detail: str) -> None:
        self.score[field].append(ok)
        if not ok:
            self.misses[field].append(detail)


def compare(acc: Accuracy, tag: str, got: dict, truth: dict) -> None:
    for field in ("name", "email", "location", "current_title", "summary"):
        acc.check(
            field,
            norm(got.get(field)) == norm(truth[field]),
            f"{tag}: {got.get(field)!r} vs {truth[field]!r}",
        )
    acc.check(
        "phone (as written)",
        got.get("phone") == truth["phone"],
        f"{tag}: {got.get('phone')!r} vs {truth['phone']!r}",
    )
    acc.check(
        "total_experience_years",
        got.get("total_experience_years") == truth["total_experience_years"],
        f"{tag}: {got.get('total_experience_years')} vs {truth['total_experience_years']}",
    )
    for field in ("skills", "languages"):
        acc.check(
            field,
            {norm(s) for s in got[field]} == {norm(s) for s in truth[field]},
            f"{tag}: {got[field]} vs {truth[field]}",
        )
    acc.check(
        "experience: role count",
        len(got["experience"]) == len(truth["experience"]),
        f"{tag}: {len(got['experience'])} vs {len(truth['experience'])}",
    )
    for i, role in enumerate(truth["experience"]):
        found = got["experience"][i] if i < len(got["experience"]) else {}
        where = f"{tag} role {i + 1}"
        for field in ("company", "title"):
            acc.check(
                f"experience: {field}",
                norm(found.get(field)) == norm(role[field]),
                f"{where}: {found.get(field)!r} vs {role[field]!r}",
            )
        end = str(role["end_year"]) if role["end_year"] else "present"
        got_end = digits(found.get("end"))[-4:] or norm(found.get("end"))
        acc.check(
            "experience: dates",
            (digits(found.get("start"))[-4:], got_end) == (str(role["start_year"]), end),
            f"{where}: {found.get('start')}-{found.get('end')} vs {role['start_year']}-{end}",
        )
        acc.check(
            "experience: highlights",
            [norm(h) for h in found.get("highlights", [])] == [norm(h) for h in role["highlights"]],
            f"{where}: {found.get('highlights')} vs {role['highlights']}",
        )
    acc.check(
        "education",
        [
            (norm(e.get("degree")), norm(e.get("institution")), e.get("year"))
            for e in got["education"]
        ]
        == [(norm(e["degree"]), norm(e["institution"]), e["year"]) for e in truth["education"]],
        f"{tag}: {got['education']} vs {truth['education']}",
    )
    acc.check(
        "certifications (none printed)",
        got["certifications"] == [],
        f"{tag}: {got['certifications']}",
    )


def unsupported_values(tag: str, got: dict, resume_text: str) -> list[str]:
    """Extracted values that do not appear in the resume text: candidate hallucinations."""
    text = norm(resume_text)
    values = [(f, got.get(f)) for f in ("name", "email", "location", "current_title", "summary")]
    values += [("skill", s) for s in got["skills"]] + [("language", s) for s in got["languages"]]
    values += [("certification", s) for s in got["certifications"]]
    for role in got["experience"]:
        values += [("company", role.get("company")), ("title", role.get("title"))]
        values += [("highlight", h) for h in role.get("highlights", [])]
        values.append(("start", role.get("start")))
        if norm(role.get("end")) != "present":
            values.append(("end", role.get("end")))
    for edu in got["education"]:
        values += [("degree", edu.get("degree")), ("institution", edu.get("institution"))]
        values.append(("education year", edu.get("year")))
    found = [
        f"{tag} {kind}: {value!r}"
        for kind, value in values
        if value is not None and norm(value) not in text
    ]
    if got.get("phone") and digits(got["phone"]) not in digits(resume_text):
        found.append(f"{tag} phone: {got['phone']!r}")
    return found


def report(data: dict, manifest: dict, state: dict, worker_log: str | None) -> str:
    by_candidate = {
        u["candidate_id"]: manifest["resumes"][u["manifest_index"]] for u in state["uploads"]
    }
    payloads = [json.loads(r["payload"]) for r in data["parsed"]]
    out = ["## Outcomes", ""]
    stages = {r["stage"]: r["n"] for r in data["stages"]}
    out.append(f"- Uploaded: {len(state['uploads'])}; stages: {stages}")
    out.append(f"- `resume.parse_failed` audit entries: {len(data['failed'])}")
    for row in data["failed"]:
        payload = json.loads(row["payload"])
        out.append(f"  - {payload['error']} after {payload['attempts']} attempt(s)")
    if worker_log is not None:
        retries = len(re.findall(r"retry application=", worker_log))
        rate_limited = worker_log.count("(429)")
        out.append(f"- Retries: {retries} (429 rate limits: {rate_limited})")

    if payloads:
        labels = {
            label for p in payloads for label in (COST_LABEL, FREE_TIER_COST_LABEL) if label in p
        }
        label = FREE_TIER_COST_LABEL if FREE_TIER_COST_LABEL in labels else COST_LABEL
        costs = [p[label] for p in payloads if p.get(label) is not None]
        llm_in = [p["llm_input_tokens"] for p in payloads]
        llm_out = [p["llm_output_tokens"] for p in payloads]
        out += ["", "## Cost", ""]
        if label == FREE_TIER_COST_LABEL:
            out.append(
                "Free tier: billed $0. Figures are `estimated_paid_tier_cost_usd`"
                " (paid list prices)."
            )
            out.append("")
        if costs:
            out.append(
                f"- Total ${sum(costs):.4f}; per resume mean ${statistics.mean(costs):.5f},"
                f" max ${max(costs):.5f}"
            )
        out.append(
            f"- LLM tokens per resume: mean {statistics.mean(llm_in):.0f} in, "
            f"{statistics.mean(llm_out):.0f} out (output includes thinking)"
        )
        estimated = any(p.get("embedding_tokens_estimated") for p in payloads)
        out.append(
            f"- Embedding tokens: {sum(p['embedding_tokens'] for p in payloads)}"
            + (" (estimated from characters; not reported by the provider)" if estimated else "")
        )
        models = sorted(
            {p["llm_model"] for p in payloads} | {p["embedding_model"] for p in payloads}
        )
        out.append(f"- Models: {', '.join(f'`{m}`' for m in models)}")

        out += ["", "## Latency (successful calls, ms)", ""]
        out += ["| Call | n | p50 | p95 | max |", "|---|---|---|---|---|"]
        series = [("LLM profile extraction", [p["llm_latency_ms"] for p in payloads])]
        if worker_log is not None:
            pattern = r"op=resume\.parse\.embedding .*? latency_ms=(\d+)"
            emb = [int(m) for m in re.findall(pattern, worker_log)]
            if emb:
                series.append(("Embedding", emb))
        for name, values in series:
            out.append(
                f"| {name} | {len(values)} | {percentile(values, 0.5):.0f} | "
                f"{percentile(values, 0.95):.0f} | {max(values):.0f} |"
            )

    rows = data["candidates"]
    if rows:
        dims = sorted({r["dims"] for r in rows})
        out += ["", "## Embeddings", ""]
        out.append(
            f"- Dimensions {dims}; models {sorted({r['embedding_model'] for r in rows})}; "
            f"L2 norm {min(r['norm'] for r in rows):.4f} to {max(r['norm'] for r in rows):.4f}"
        )

    acc, hallucinated = Accuracy(), []
    for row in rows:
        truth = by_candidate[row["id"]]
        got = json.loads(row["profile"])
        tag = Path(truth["file"]).name
        compare(acc, tag, got, truth)
        hallucinated += unsupported_values(tag, got, row["resume_text"])

    out += ["", f"## Per-field accuracy against the manifest ({len(rows)} parsed resumes)", ""]
    out += ["Case- and whitespace-insensitive; punctuation must match.", ""]
    out += ["| Field | Correct | % |", "|---|---|---|"]
    for field, oks in acc.score.items():
        out.append(f"| {field} | {sum(oks)}/{len(oks)} | {100 * sum(oks) / len(oks):.1f} |")
    for field, items in acc.misses.items():
        out += ["", f"Misses: {field} ({len(items)})", ""]
        out += [f"- {item[:240]}" for item in items[:10]]
        if len(items) > 10:
            out.append(f"- ... {len(items) - 10} more")

    out += ["", "## Hallucination check", ""]
    out.append(
        "Every extracted value is searched for in the text extracted from the same PDF "
        "(case- and whitespace-insensitive; phone by digits)."
    )
    out += ["", f"- Values not found in the resume text: {len(hallucinated)}"]
    out += [f"  - {item[:240]}" for item in hallucinated[:20]]
    return "\n".join(out) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data", type=Path, default=Path("data"), help="generator output folder")
    parser.add_argument("--state", type=Path, help="default: <data>/parse_batch.json")
    parser.add_argument(
        "--worker-log", type=Path, help="worker output, for retries and embedding latency"
    )
    parser.add_argument("--out", type=Path, help="write Markdown here instead of printing it")
    args = parser.parse_args()

    manifest = json.loads((args.data / "manifest.json").read_text())
    state = json.loads((args.state or args.data / "parse_batch.json").read_text())
    worker_log = args.worker_log.read_text() if args.worker_log else None
    markdown = report(asyncio.run(load(state)), manifest, state, worker_log)
    if args.out:
        args.out.write_text(markdown)
        print(f"wrote {args.out}")
    else:
        print(markdown, end="")


if __name__ == "__main__":
    main()
