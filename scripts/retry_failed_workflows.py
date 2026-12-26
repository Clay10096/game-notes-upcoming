#!/usr/bin/env python3
"""Retry recent failed production workflows after a one-hour cooldown.

This controller never touches snapshots or deployment credentials. GitHub keeps
the run ID and increments run_attempt, so retries have a persistent limit even
when a runner never starts. Run with --dry-run to inspect without retrying.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo
import urllib.error
import urllib.parse
import urllib.request

WORKFLOWS = ("jp.yml", "hk.yml", "us.yml", "pages.yml")
RETRY_AFTER = timedelta(hours=1)
MAX_AGE = timedelta(hours=24)
MAX_ATTEMPTS = 3  # Original attempt plus at most two retries, including manual ones.


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo else None
    except ValueError:
        return None


def latest_run(runs, branch):
    candidates = [run for run in runs
                  if run.get("head_branch") == branch
                  and run.get("event") in {"schedule", "workflow_dispatch", "push"}
                  and timestamp(run.get("created_at"))]
    return max(candidates, key=lambda run: (timestamp(run["created_at"]), run["id"]),
               default=None)


def eligible(run, now):
    if not run or run.get("status") != "completed":
        return False
    if run.get("conclusion") not in {"failure", "timed_out", "cancelled"}:
        return False
    attempt = run.get("run_attempt")
    if type(attempt) is not int or not 1 <= attempt < MAX_ATTEMPTS:
        return False
    created = timestamp(run.get("created_at"))
    completed = timestamp(run.get("updated_at"))
    # updated_at is at least as late as completion: subsequent GitHub updates
    # can delay a retry, but cannot cause one to run before the one-hour wait.
    return bool(created and completed and created <= completed <= now
                and now - created < MAX_AGE and now - completed >= RETRY_AFTER)


class GitHub:
    def __init__(self, repository, token):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository) or not token:
            raise ValueError("GITHUB_REPOSITORY and GITHUB_TOKEN must be configured")
        self.prefix = f"/repos/{repository}"
        self.token = token

    def request(self, path, method="GET", body=None):
        request = urllib.request.Request(
            "https://api.github.com" + self.prefix + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2026-03-10",
                     "User-Agent": "GameNotesWorkflowRecovery"})
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                payload = response.read()
                return json.loads(payload) if payload else None
        except urllib.error.HTTPError as error:
            # Do not log headers, credentials, or API response bodies.
            raise RuntimeError(f"GitHub API {method} {path}: HTTP {error.code}") from None
        except urllib.error.URLError:
            raise RuntimeError("GitHub API connection failed") from None

    def runs(self, workflow, branch):
        query = urllib.parse.urlencode({"branch": branch, "per_page": 30})
        return self.request(f"/actions/workflows/{workflow}/runs?{query}")["workflow_runs"]

    def runner_cancelled(self, run):
        # Preserve deliberate manual cancellations. Only retry cancellations
        # explicitly annotated by GitHub as failure to acquire a hosted runner.
        jobs = self.request(f"/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")["jobs"]
        for job in jobs:
            if job.get("conclusion") != "cancelled":
                continue
            url = job.get("check_run_url", "")
            match = re.fullmatch(re.escape("https://api.github.com" + self.prefix)
                                 + r"/check-runs/(\d+)", url, flags=re.IGNORECASE)
            if not match:
                continue
            notes = self.request(f"/check-runs/{match[1]}/annotations?per_page=100")
            if any("job was not acquired by runner" in str(note.get("message", "")).lower()
                   for note in notes):
                return True
        return False

    def dispatch(self, workflow, branch):
        return self.request(f"/actions/workflows/{workflow}/dispatches", "POST", {"ref": branch})

    def rerun(self, run_id):
        # Re-run the entire workflow: the HK probe/dependencies and publish
        # steps must also run after an infrastructure cancellation.
        return self.request(f"/actions/runs/{run_id}/rerun", "POST")


FEEDS = ("upcoming-ns2-", "upcoming-ps5-")
ZONES = {"hk": "Asia/Hong_Kong", "jp": "Asia/Tokyo", "us": "America/Los_Angeles"}
DATA = Path(__file__).resolve().parents[1] / "site" / "data"


def current_day(region, now, directory):
    """A successful midday probe alone is not evidence of a complete day."""
    local = now.astimezone(ZoneInfo(ZONES[region]))
    for prefix in FEEDS:
        try:
            state = json.loads((directory / f"{prefix}{region}.status.json").read_text())
            stamp = timestamp(state.get("lastSuccessAt"))
            if (state.get("status") != "success" or state.get("region") != region.upper()
                    or not stamp or stamp > now or stamp.astimezone(local.tzinfo).date() != local.date()):
                return False
        except (OSError, ValueError, AttributeError):
            return False
    return True


def catchup_due(workflow, run, now, directory):
    if directory is None or workflow == "pages.yml":
        return False
    region = workflow.split(".")[0]
    local = now.astimezone(ZoneInfo(ZONES[region]))
    # Allow the native 00:05 daily run fifteen minutes to start.
    if (local.hour == 0 and local.minute < 20) or current_day(region, now, directory):
        return False
    if run is None:
        return True
    if run["status"] != "completed":
        return False
    created = timestamp(run["created_at"]).astimezone(local.tzinfo)
    finished = timestamp(run.get("updated_at"))
    if not finished or finished > now:
        return False
    if run.get("conclusion") != "success" and now - finished < RETRY_AFTER:
        return False
    # At most one automatic dispatch per local day. Further attempts must
    # use the original run id, cooldown and persistent run_attempt counter.
    return created.date() < local.date()


def production_runs(api, workflow, branch):
    runs = [r for r in api.runs(workflow, branch) if r.get("head_branch") == branch
            and r.get("event") in {"schedule", "workflow_dispatch", "push"}]
    if any(r.get("status") != "completed" for r in runs):
        return None, True
    return latest_run([r for r in runs if r.get("display_title") != "HK listing recovery probe"
                       or r.get("conclusion") != "success"], branch), False



def recover_one(api, workflow, branch, now, dry_run, directory=None):
    run, busy = production_runs(api, workflow, branch)
    if busy:
        return None
    if catchup_due(workflow, run, now, directory):
        current, busy = production_runs(api, workflow, branch)
        if busy or not catchup_due(workflow, current, now, directory):
            return None
        if not dry_run:
            api.dispatch(workflow, branch)
        print(f"{'Would backfill' if dry_run else 'Backfill requested'}: {workflow}")
        return workflow
    if not eligible(run, now):
        return None
    if run["conclusion"] == "cancelled" and not api.runner_cancelled(run):
        return None
    # Another check or a person may have re-run/replaced this attempt.
    # Re-read immediately before the write, inside a serialized controller.
    current, busy = production_runs(api, workflow, branch)
    if busy or not eligible(current, now) or current["id"] != run["id"]:
        return None
    if current["run_attempt"] != run["run_attempt"]:
        return None
    if not dry_run:
        api.rerun(run["id"])
    print(f"{'Would retry' if dry_run else 'Retry requested'}: {workflow}, "
          f"run {run['id']}, attempt {run['run_attempt'] + 1}/{MAX_ATTEMPTS}")
    return run["id"]


def recover(api, branch, now, dry_run=False, directory=None):
    retried, errors = [], []
    for workflow in WORKFLOWS:
        try:
            run_id = recover_one(api, workflow, branch, now, dry_run, directory)
            if run_id:
                retried.append(run_id)
        except RuntimeError as error:
            # One inaccessible run must not block recovery of another region.
            print(f"Could not check {workflow}: {error}")
            errors.append(workflow)
    if errors:
        raise RuntimeError("Retry checks failed for " + ", ".join(errors))
    if not retried:
        print("No failed production workflows are due for retry.")
    return retried


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check-region", choices=ZONES)
    args = parser.parse_args()
    if args.check_region:
        fresh = current_day(args.check_region, datetime.now(timezone.utc), DATA)
        print("refresh=" + ("false" if fresh else "true"))
        raise SystemExit(0)
    api = GitHub(os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", ""))
    recover(api, os.environ.get("DEFAULT_BRANCH", "main"),
            datetime.now(timezone.utc), dry_run=args.dry_run, directory=DATA)
