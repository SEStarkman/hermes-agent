#!/usr/bin/env python3
"""Pause Hermes cron jobs that should not run during the NBA offseason.

The script is intentionally job-registry based: it pauses Hermes cron jobs
without deleting them, so operators can resume the same jobs when the season
starts again.

Usage:

    python scripts/pause_nba_offseason.py
    python scripts/pause_nba_offseason.py --apply

By default this is a dry run. Pass ``--apply`` to write the pause state.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hermes_constants import get_hermes_home


NBA_PATTERNS = {
    "nba": re.compile(r"\bnba\b", re.IGNORECASE),
    "national_basketball_association": re.compile(r"national\s+basketball\s+association", re.IGNORECASE),
    "basketball": re.compile(r"\bbasketball\b", re.IGNORECASE),
    "stats_nba": re.compile(r"stats\.nba\.com", re.IGNORECASE),
}

BETTER_BETS_PATTERNS = {
    "better_bets": re.compile(r"\bbetter[-_\s]+bets?\b", re.IGNORECASE),
    "best_bets": re.compile(r"\bbest[-_\s]+bets?\b", re.IGNORECASE),
}

BILLING_PATTERNS = {
    "billing": re.compile(r"\bbilling\b", re.IGNORECASE),
    "charge": re.compile(r"\bcharg(?:e|es|ed|ing)\b", re.IGNORECASE),
    "subscription": re.compile(r"\bsubscriptions?\b", re.IGNORECASE),
    "subscriber": re.compile(r"\bsubscribers?\b", re.IGNORECASE),
    "stripe": re.compile(r"\bstripe\b", re.IGNORECASE),
    "payment": re.compile(r"\bpayments?\b", re.IGNORECASE),
    "invoice": re.compile(r"\binvoices?\b", re.IGNORECASE),
    "renewal": re.compile(r"\brenewals?\b", re.IGNORECASE),
    "checkout": re.compile(r"\bcheckout\b", re.IGNORECASE),
}

GCP_PATTERNS = {
    "gcp": re.compile(r"\bgcp\b", re.IGNORECASE),
    "google_cloud": re.compile(r"google\s+cloud", re.IGNORECASE),
    "bigquery": re.compile(r"\bbigquery\b", re.IGNORECASE),
    "firestore": re.compile(r"\bfirestore\b", re.IGNORECASE),
    "cloud_run": re.compile(r"\bcloud\s+run\b", re.IGNORECASE),
    "pubsub": re.compile(r"\bpub/?sub\b|\bpubsub\b", re.IGNORECASE),
    "gcs": re.compile(r"\bgs://|\bgcs\b|\bstorage\s+bucket\b", re.IGNORECASE),
}

DATA_PULL_PATTERNS = {
    "pull": re.compile(r"\bpull(?:s|ed|ing)?\b", re.IGNORECASE),
    "fetch": re.compile(r"\bfetch(?:es|ed|ing)?\b", re.IGNORECASE),
    "sync": re.compile(r"\bsync(?:s|ed|ing)?\b", re.IGNORECASE),
    "ingest": re.compile(r"\bingest(?:s|ed|ing|ion)?\b", re.IGNORECASE),
    "backfill": re.compile(r"\bbackfill(?:s|ed|ing)?\b", re.IGNORECASE),
    "write": re.compile(r"\bwrit(?:e|es|ing|ten)\b", re.IGNORECASE),
    "upload": re.compile(r"\bupload(?:s|ed|ing)?\b", re.IGNORECASE),
    "export": re.compile(r"\bexport(?:s|ed|ing)?\b", re.IGNORECASE),
}


def default_hermes_home() -> Path:
    return get_hermes_home().expanduser()


def default_jobs_file() -> Path:
    return default_hermes_home() / "cron" / "jobs.json"


def _flatten(value: Any) -> Iterable[str]:
    if value is None:
        return
    if isinstance(value, dict):
        for key, child in value.items():
            yield str(key)
            yield from _flatten(child)
        return
    if isinstance(value, (list, tuple, set)):
        for child in value:
            yield from _flatten(child)
        return
    yield str(value)


def _safe_script_content(job: dict[str, Any], scripts_dir: Path, limit: int = 200_000) -> str:
    script = str(job.get("script") or "").strip()
    if not script or script.startswith(("/", "~")) or ".." in Path(script).parts:
        return ""

    path = (scripts_dir / script).resolve()
    try:
        path.relative_to(scripts_dir.resolve())
    except ValueError:
        return ""
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def searchable_text(job: dict[str, Any], scripts_dir: Path | None = None, scan_script_contents: bool = True) -> str:
    pieces = list(_flatten(job))
    if scripts_dir and scan_script_contents:
        content = _safe_script_content(job, scripts_dir)
        if content:
            pieces.append(content)
    return "\n".join(pieces)


def matching_terms(text: str, patterns: dict[str, re.Pattern[str]]) -> list[str]:
    return [name for name, pattern in patterns.items() if pattern.search(text)]


def classify_job(
    job: dict[str, Any],
    scripts_dir: Path | None = None,
    *,
    scan_script_contents: bool = True,
    include_global_billing: bool = False,
) -> dict[str, Any] | None:
    text = searchable_text(job, scripts_dir, scan_script_contents=scan_script_contents)
    nba_terms = matching_terms(text, NBA_PATTERNS)
    better_bets_terms = matching_terms(text, BETTER_BETS_PATTERNS)
    billing_terms = matching_terms(text, BILLING_PATTERNS)
    gcp_terms = matching_terms(text, GCP_PATTERNS)
    data_terms = matching_terms(text, DATA_PULL_PATTERNS)

    categories: list[str] = []
    if nba_terms:
        categories.append("nba")
    if better_bets_terms:
        categories.append("better_bets")
    if billing_terms:
        categories.append("billing")
    if gcp_terms:
        categories.append("gcp")
    if data_terms:
        categories.append("data_pull_or_write")

    should_pause = bool(nba_terms)
    if include_global_billing and billing_terms:
        should_pause = True

    if not should_pause:
        return None

    return {
        "id": str(job.get("id") or ""),
        "name": str(job.get("name") or ""),
        "enabled": bool(job.get("enabled", True)),
        "state": str(job.get("state") or ""),
        "script": job.get("script"),
        "schedule": job.get("schedule_display") or job.get("schedule"),
        "categories": categories,
        "matched_terms": {
            "nba": nba_terms,
            "better_bets": better_bets_terms,
            "billing": billing_terms,
            "gcp": gcp_terms,
            "data_pull_or_write": data_terms,
        },
    }


def find_candidates(
    jobs: list[dict[str, Any]],
    scripts_dir: Path | None = None,
    *,
    scan_script_contents: bool = True,
    include_global_billing: bool = False,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for job in jobs:
        classified = classify_job(
            job,
            scripts_dir,
            scan_script_contents=scan_script_contents,
            include_global_billing=include_global_billing,
        )
        if classified:
            candidates.append(classified)
    return candidates


def load_jobs_file(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not path.exists():
        return {"jobs": []}, []
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    jobs = data.get("jobs") or []
    if not isinstance(jobs, list):
        raise ValueError(f"{path} does not contain a JSON object with a jobs list")
    return data, jobs


def pause_candidates(
    jobs: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    *,
    reason: str,
    now: str,
) -> list[dict[str, Any]]:
    candidate_ids = {candidate["id"] for candidate in candidates}
    changed: list[dict[str, Any]] = []
    for job in jobs:
        if str(job.get("id") or "") not in candidate_ids:
            continue
        if not job.get("enabled", True) and job.get("state") == "paused":
            continue
        job["enabled"] = False
        job["state"] = "paused"
        job["paused_at"] = now
        job["paused_reason"] = reason
        changed.append({"id": str(job.get("id") or ""), "name": str(job.get("name") or "")})
    return changed


def atomic_write_jobs_file(path: Path, data: dict[str, Any], jobs: list[dict[str, Any]], now: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(data)
    data["jobs"] = jobs
    data["updated_at"] = now

    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".jobs_", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _gcloud_job_location(job: dict[str, Any]) -> str:
    location = str(job.get("locationId") or job.get("location") or "").strip()
    if location:
        return location
    name = str(job.get("name") or "")
    match = re.search(r"/locations/([^/]+)/jobs/", name)
    return match.group(1) if match else ""


def _gcloud_job_id(job: dict[str, Any]) -> str:
    short_name = str(job.get("name") or "").rstrip("/").rsplit("/", 1)[-1]
    return str(job.get("id") or short_name or "")


def load_gcloud_scheduler_jobs(
    *,
    project: str,
    locations: list[str],
    gcloud_bin: str,
) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    target_locations = locations or [""]
    for location in target_locations:
        cmd = [
            gcloud_bin,
            "scheduler",
            "jobs",
            "list",
            "--project",
            project,
            "--format=json",
        ]
        if location:
            cmd.extend(["--location", location])
        completed = subprocess.run(cmd, check=True, capture_output=True, text=True)
        loaded = json.loads(completed.stdout or "[]")
        if not isinstance(loaded, list):
            raise ValueError("gcloud scheduler jobs list did not return a JSON list")
        for job in loaded:
            if isinstance(job, dict):
                job.setdefault("id", _gcloud_job_id(job))
                if location:
                    job.setdefault("location", location)
                jobs.append(job)
    return jobs


def pause_gcloud_scheduler_jobs(
    candidates: list[dict[str, Any]],
    *,
    project: str,
    gcloud_bin: str,
) -> list[dict[str, Any]]:
    changed: list[dict[str, Any]] = []
    for candidate in candidates:
        job = candidate.get("raw_job") or {}
        location = _gcloud_job_location(job)
        job_id = _gcloud_job_id(job)
        if not location or not job_id:
            continue
        cmd = [
            gcloud_bin,
            "scheduler",
            "jobs",
            "pause",
            job_id,
            "--project",
            project,
            "--location",
            location,
            "--quiet",
        ]
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        changed.append({"id": job_id, "name": candidate.get("name") or job_id, "location": location})
    return changed


def find_gcloud_candidates(
    jobs: list[dict[str, Any]],
    *,
    include_global_billing: bool,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for job in jobs:
        classified = classify_job(
            job,
            None,
            scan_script_contents=False,
            include_global_billing=include_global_billing,
        )
        if not classified:
            continue
        classified["id"] = _gcloud_job_id(job)
        classified["raw_job"] = job
        classified["location"] = _gcloud_job_location(job)
        candidates.append(classified)
    return candidates


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Pause Hermes cron jobs related to NBA billing, NBA data pulls, and NBA GCP writes.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write pause changes. Without this flag the script only reports what would change.",
    )
    parser.add_argument(
        "--jobs-file",
        type=Path,
        default=default_jobs_file(),
        help="Cron jobs file to inspect. Defaults to $HERMES_HOME/cron/jobs.json.",
    )
    parser.add_argument(
        "--scripts-dir",
        type=Path,
        default=default_hermes_home() / "scripts",
        help="Hermes scripts directory used to scan referenced job scripts.",
    )
    parser.add_argument(
        "--no-script-scan",
        action="store_true",
        help="Do not scan the contents of referenced Hermes job scripts.",
    )
    parser.add_argument(
        "--include-global-billing",
        action="store_true",
        help="Also pause non-NBA billing/subscription jobs. Use only when the whole environment is seasonal.",
    )
    parser.add_argument(
        "--reason",
        default="NBA offseason pause: stop NBA subscription charges, NBA data pulls, and NBA GCP writes until reactivated before next season.",
        help="Paused reason stored on each affected job.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print a JSON report instead of human-readable text.",
    )
    parser.add_argument(
        "--gcloud-project",
        help="Optional GCP project containing Cloud Scheduler jobs to inspect.",
    )
    parser.add_argument(
        "--gcloud-location",
        action="append",
        default=[],
        help="Cloud Scheduler location to inspect. Repeat for multiple locations. If omitted, gcloud default listing behavior is used.",
    )
    parser.add_argument(
        "--gcloud-bin",
        default="gcloud",
        help="gcloud executable to use for optional Cloud Scheduler support.",
    )
    parser.add_argument(
        "--pause-gcloud-scheduler",
        action="store_true",
        help="Include matching GCP Cloud Scheduler jobs. Requires --gcloud-project.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    jobs_file = args.jobs_file.expanduser()
    scripts_dir = args.scripts_dir.expanduser()
    now = datetime.now(timezone.utc).isoformat()

    data, jobs = load_jobs_file(jobs_file)
    candidates = find_candidates(
        jobs,
        scripts_dir,
        scan_script_contents=not args.no_script_scan,
        include_global_billing=args.include_global_billing,
    )
    changed: list[dict[str, Any]] = []
    if args.apply and candidates:
        changed = pause_candidates(jobs, candidates, reason=args.reason, now=now)
        atomic_write_jobs_file(jobs_file, data, jobs, now)

    gcloud_candidates: list[dict[str, Any]] = []
    gcloud_changed: list[dict[str, Any]] = []
    if args.pause_gcloud_scheduler:
        if not args.gcloud_project:
            raise SystemExit("--pause-gcloud-scheduler requires --gcloud-project")
        gcloud_jobs = load_gcloud_scheduler_jobs(
            project=args.gcloud_project,
            locations=args.gcloud_location,
            gcloud_bin=args.gcloud_bin,
        )
        gcloud_candidates = find_gcloud_candidates(
            gcloud_jobs,
            include_global_billing=args.include_global_billing,
        )
        if args.apply and gcloud_candidates:
            gcloud_changed = pause_gcloud_scheduler_jobs(
                gcloud_candidates,
                project=args.gcloud_project,
                gcloud_bin=args.gcloud_bin,
            )

    report = {
        "mode": "apply" if args.apply else "dry_run",
        "jobs_file": str(jobs_file),
        "scripts_dir": str(scripts_dir),
        "total_jobs": len(jobs),
        "matched_jobs": len(candidates),
        "paused_jobs": len(changed),
        "candidates": candidates,
        "changed": changed,
        "gcloud_project": args.gcloud_project,
        "gcloud_locations": args.gcloud_location,
        "gcloud_matched_jobs": len(gcloud_candidates),
        "gcloud_paused_jobs": len(gcloud_changed),
        "gcloud_candidates": [
            {k: v for k, v in candidate.items() if k != "raw_job"}
            for candidate in gcloud_candidates
        ],
        "gcloud_changed": gcloud_changed,
    }

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    print(f"NBA offseason pause ({report['mode']})")
    print(f"Jobs file: {jobs_file}")
    print(f"Matched jobs: {len(candidates)} of {len(jobs)}")
    if args.pause_gcloud_scheduler:
        print(f"Matched Cloud Scheduler jobs: {len(gcloud_candidates)}")
    if not candidates:
        print("No NBA-related Hermes cron jobs matched.")
        if not gcloud_candidates:
            return 0

    for candidate in candidates:
        status = "paused" if any(item["id"] == candidate["id"] for item in changed) else "would pause"
        if not candidate["enabled"] and candidate["state"] == "paused":
            status = "already paused"
        print(f"- {candidate['id']} {candidate['name']} [{status}]")
        print(f"  categories: {', '.join(candidate['categories'])}")
    for candidate in gcloud_candidates:
        status = "paused" if any(item["id"] == candidate["id"] for item in gcloud_changed) else "would pause"
        print(f"- gcloud:{candidate.get('location') or '?'}:{candidate['id']} {candidate['name']} [{status}]")
        print(f"  categories: {', '.join(candidate['categories'])}")
    if not args.apply:
        print("Run again with --apply to pause these jobs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
