r"""Upload generated resumes to a running API and wait until the worker has processed them.

Creates one job per generated JD (once per state file), uploads each resume to the job for its
role, and records which candidate/application came from which manifest entry, so
parse_accuracy_report.py can compare the results with the manifest. Needs the API and the
resume.parse worker running against the same database as DATABASE_URL in .env, and a
recruiter or admin account (Phase 4): the password is read from HIREOPS_PASSWORD or, if that
is unset, a hidden prompt.

    uv run --project backend python backend/scripts/run_parse_batch.py \
        --email you@agency.in --first 1 --last 1
    uv run --project backend python backend/scripts/run_parse_batch.py \
        --email you@agency.in --first 2 --last 30

The state file (default <data>/parse_batch.json, git-ignored with data/) is appended to across
runs; delete it to start a fresh batch.
"""

import argparse
import asyncio
import getpass
import json
import os
import sys
import time
from pathlib import Path

import asyncpg
import httpx2
from sqlalchemy.engine import make_url

from hireops.core.config import get_settings


def asyncpg_dsn(database_url: str) -> str:
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


def wait_for_api(client: httpx2.Client) -> None:
    for _ in range(60):
        try:
            if client.get("/health").status_code == 200:
                return
        except httpx2.TransportError:
            pass
        time.sleep(0.5)
    sys.exit(f"API at {client.base_url} is not healthy")


def login(client: httpx2.Client, email: str, password: str) -> None:
    """Log in; the client keeps the session cookie and sends the CSRF header from now on."""
    response = client.post("/auth/login", json={"email": email, "password": password})
    if response.status_code != 200:
        sys.exit(f"login failed ({response.status_code}): {response.json().get('detail')}")
    client.headers["X-CSRF-Token"] = client.cookies["hireops_csrf"]


def upload(args: argparse.Namespace, state: dict, manifest: dict, password: str) -> list[str]:
    application_ids = []
    with httpx2.Client(base_url=args.api, timeout=30) as client:
        wait_for_api(client)
        login(client, args.email, password)
        if not state["jobs"]:
            for jd_file in manifest["jds"]:
                role = Path(jd_file).stem.split("_", 2)[2]  # jd_01_backend_python -> backend_python
                body = json.loads((args.data / jd_file).read_text())
                response = client.post("/jobs", json=body)
                response.raise_for_status()
                state["jobs"][role] = response.json()["id"]

        for index, entry in enumerate(manifest["resumes"], start=1):
            if not args.first <= index <= args.last:
                continue
            path = args.data / entry["file"]
            response = client.post(
                f"/jobs/{state['jobs'][entry['role']]}/applications",
                files={"file": (path.name, path.read_bytes(), "application/pdf")},
            )
            response.raise_for_status()
            accepted = response.json()
            state["uploads"].append(
                {**accepted, "manifest_index": index - 1, "uploaded_at": time.time()}
            )
            application_ids.append(accepted["application_id"])
            print(f"{entry['file']}: {response.status_code} {accepted['stage']}")
    return application_ids


async def wait_until_processed(application_ids: list[str], within_seconds: float) -> dict:
    connection = await asyncpg.connect(asyncpg_dsn(get_settings().database_url))
    try:
        deadline = time.monotonic() + within_seconds
        while True:
            rows = await connection.fetch(
                "SELECT stage, count(*) AS n FROM applications WHERE id = ANY($1::uuid[])"
                " GROUP BY stage",
                application_ids,
            )
            stages = {row["stage"]: row["n"] for row in rows}
            if "received" not in stages or time.monotonic() > deadline:
                return stages
            await asyncio.sleep(2)
    finally:
        await connection.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data", type=Path, default=Path("data"), help="generator output folder")
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--email", required=True, help="a recruiter or admin account")
    parser.add_argument("--state", type=Path, help="default: <data>/parse_batch.json")
    parser.add_argument("--first", type=int, default=1, help="first resume (1-based)")
    parser.add_argument("--last", type=int, default=30, help="last resume (inclusive)")
    parser.add_argument("--wait-seconds", type=float, default=600, help="0 to skip waiting")
    args = parser.parse_args()

    state_path = args.state or args.data / "parse_batch.json"
    manifest = json.loads((args.data / "manifest.json").read_text())
    state = (
        json.loads(state_path.read_text()) if state_path.exists() else {"jobs": {}, "uploads": []}
    )
    password = os.environ.get("HIREOPS_PASSWORD") or getpass.getpass("Password: ")
    try:
        application_ids = upload(args, state, manifest, password)
    finally:
        state_path.write_text(json.dumps(state, indent=2) + "\n")
    print(f"{len(application_ids)} uploaded; state in {state_path}")

    if application_ids and args.wait_seconds > 0:
        started = time.monotonic()
        stages = asyncio.run(wait_until_processed(application_ids, args.wait_seconds))
        print(f"after {time.monotonic() - started:.0f}s: {stages}")
        if "received" in stages:
            sys.exit("timed out with applications still in stage 'received'")


if __name__ == "__main__":
    main()
