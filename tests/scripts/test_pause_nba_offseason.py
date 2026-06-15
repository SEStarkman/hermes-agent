from pathlib import Path
import importlib.util
import json


SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "pause_nba_offseason.py"
SPEC = importlib.util.spec_from_file_location("pause_nba_offseason", SCRIPT_PATH)
pause_nba_offseason = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(pause_nba_offseason)


def test_finds_and_pauses_nba_jobs_without_touching_generic_gcp_job(tmp_path):
    jobs = [
        {
            "id": "nba_charge",
            "name": "NBA subscription charging",
            "prompt": "Charge NBA subscribers through Stripe.",
            "enabled": True,
            "state": "scheduled",
        },
        {
            "id": "nba_ingest",
            "name": "NBA BigQuery ingest",
            "prompt": "Fetch NBA game data and write rows into BigQuery.",
            "enabled": True,
            "state": "scheduled",
        },
        {
            "id": "gcp_spend",
            "name": "GCP daily spend + alerting",
            "prompt": "Report Google Cloud billing export health.",
            "enabled": True,
            "state": "scheduled",
        },
    ]

    candidates = pause_nba_offseason.find_candidates(jobs, tmp_path)
    changed = pause_nba_offseason.pause_candidates(
        jobs,
        candidates,
        reason="offseason",
        now="2026-06-15T00:00:00+00:00",
    )

    assert {candidate["id"] for candidate in candidates} == {"nba_charge", "nba_ingest"}
    assert {job["id"] for job in changed} == {"nba_charge", "nba_ingest"}
    assert jobs[0]["state"] == "paused"
    assert jobs[1]["state"] == "paused"
    assert jobs[2]["state"] == "scheduled"
    assert jobs[2]["enabled"] is True


def test_records_better_bets_as_explicit_category(tmp_path):
    jobs = [
        {
            "id": "nba_better_bets",
            "name": "NBA Better Bets daily card",
            "prompt": "Generate the Better Bets NBA slate and odds notes.",
            "enabled": True,
            "state": "scheduled",
        }
    ]

    candidates = pause_nba_offseason.find_candidates(jobs, tmp_path)

    assert [candidate["id"] for candidate in candidates] == ["nba_better_bets"]
    assert "nba" in candidates[0]["categories"]
    assert "better_bets" in candidates[0]["categories"]
    assert "better_bets" in candidates[0]["matched_terms"]["better_bets"]


def test_scans_referenced_script_contents_for_nba_signals(tmp_path):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "daily_sync.py").write_text(
        "endpoint = 'https://stats.nba.com/stats/scoreboard'\n"
        "destination = 'BigQuery nba_games table'\n",
        encoding="utf-8",
    )
    jobs = [
        {
            "id": "script_job",
            "name": "daily sports sync",
            "prompt": "Run the scheduled sync.",
            "script": "daily_sync.py",
            "enabled": True,
            "state": "scheduled",
        }
    ]

    candidates = pause_nba_offseason.find_candidates(jobs, scripts_dir)

    assert [candidate["id"] for candidate in candidates] == ["script_job"]
    assert "stats_nba" in candidates[0]["matched_terms"]["nba"]
    assert "bigquery" in candidates[0]["matched_terms"]["gcp"]


def test_global_billing_jobs_require_explicit_opt_in(tmp_path):
    jobs = [
        {
            "id": "stripe_all",
            "name": "subscription renewal charges",
            "prompt": "Charge customer subscriptions in Stripe.",
            "enabled": True,
            "state": "scheduled",
        }
    ]

    assert pause_nba_offseason.find_candidates(jobs, tmp_path) == []
    candidates = pause_nba_offseason.find_candidates(
        jobs,
        tmp_path,
        include_global_billing=True,
    )

    assert [candidate["id"] for candidate in candidates] == ["stripe_all"]
    assert "billing" in candidates[0]["categories"]


def test_main_apply_pauses_matching_jobs_file(tmp_path, capsys):
    jobs_file = tmp_path / "jobs.json"
    jobs_file.write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": "nba_better_bets",
                        "name": "NBA Better Bets billing",
                        "prompt": "Charge NBA Better Bets subscribers.",
                        "enabled": True,
                        "state": "scheduled",
                    },
                    {
                        "id": "morning_brief",
                        "name": "Morning brief",
                        "prompt": "Send the daily morning brief.",
                        "enabled": True,
                        "state": "scheduled",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    rc = pause_nba_offseason.main(
        [
            "--apply",
            "--jobs-file",
            str(jobs_file),
            "--scripts-dir",
            str(tmp_path / "scripts"),
        ]
    )
    out = capsys.readouterr().out
    data = json.loads(jobs_file.read_text(encoding="utf-8"))
    jobs_by_id = {job["id"]: job for job in data["jobs"]}

    assert rc == 0
    assert "Matched jobs: 1 of 2" in out
    assert jobs_by_id["nba_better_bets"]["enabled"] is False
    assert jobs_by_id["nba_better_bets"]["state"] == "paused"
    assert jobs_by_id["nba_better_bets"]["paused_reason"].startswith("NBA offseason pause")
    assert jobs_by_id["morning_brief"]["enabled"] is True
    assert jobs_by_id["morning_brief"]["state"] == "scheduled"
    assert data["updated_at"]


def test_find_gcloud_candidates_keeps_raw_job_location_mapping():
    jobs = [
        {
            "name": "projects/p/locations/us-central1/jobs/generic-billing",
            "description": "Report subscription billing totals.",
            "locationId": "us-central1",
        },
        {
            "name": "projects/p/locations/us-east1/jobs/nba-better-bets",
            "description": "Fetch NBA Better Bets slate.",
            "locationId": "us-east1",
        },
    ]

    candidates = pause_nba_offseason.find_gcloud_candidates(
        jobs,
        include_global_billing=False,
    )

    assert [candidate["id"] for candidate in candidates] == ["nba-better-bets"]
    assert candidates[0]["location"] == "us-east1"
    assert candidates[0]["raw_job"] is jobs[1]
