from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import retry_failed_workflows as retry

NOW = datetime(2026, 10, 2, 2, tzinfo=timezone.utc)


def run(**changes):
    result = {"id": 10, "head_branch": "main", "event": "schedule",
              "created_at": (NOW - timedelta(hours=3)).isoformat(),
              "updated_at": (NOW - timedelta(hours=1)).isoformat(),
              "status": "completed", "conclusion": "failure", "run_attempt": 1}
    result.update(changes)
    return result


class FakeAPI:
    def __init__(self, runs, next_runs=None, cancelled_by_runner=True):
        self.first = runs
        self.second = next_runs if next_runs is not None else runs
        self.reads = {}
        self.writes = []
        self.cancelled_by_runner = cancelled_by_runner

    def runs(self, workflow, branch):
        self.reads[workflow] = self.reads.get(workflow, 0) + 1
        if workflow != "jp.yml":
            return []
        return deepcopy(self.first if self.reads[workflow] == 1 else self.second)

    def runner_cancelled(self, run):
        return self.cancelled_by_runner

    def rerun(self, run_id):
        self.writes.append(run_id)


class RetryTests(unittest.TestCase):
    def recover(self, api, dry_run=False):
        with redirect_stdout(StringIO()):
            return retry.recover(api, "main", NOW, dry_run)

    def test_waits_full_hour_after_latest_failure(self):
        self.assertTrue(retry.eligible(run(), NOW))
        self.assertFalse(retry.eligible(run(updated_at=(NOW - timedelta(minutes=59, seconds=59)).isoformat()), NOW))
        self.assertFalse(retry.eligible(run(run_attempt=2, updated_at=NOW.isoformat()), NOW))

    def test_success_or_active_workflow_is_never_retried(self):
        for status in ("queued", "in_progress", "waiting", "pending", "requested"):
            self.assertFalse(retry.eligible(run(status=status), NOW))
        for conclusion in ("success", "skipped", "neutral", "action_required", None):
            self.assertFalse(retry.eligible(run(conclusion=conclusion), NOW))

    def test_maximum_three_attempts_including_manual_retries(self):
        self.assertTrue(retry.eligible(run(run_attempt=2), NOW))
        for attempt in (3, 4, 0, None, "2", True):
            self.assertFalse(retry.eligible(run(run_attempt=attempt), NOW))

    def test_ignores_stale_or_invalid_timestamps(self):
        self.assertFalse(retry.eligible(run(created_at=(NOW - timedelta(days=1)).isoformat()), NOW))
        for date in (None, "not a date", "2026-10-02T01:00:00"):
            self.assertFalse(retry.eligible(run(updated_at=date), NOW))
        self.assertFalse(retry.eligible(run(updated_at=(NOW + timedelta(hours=1)).isoformat()), NOW))

    def test_newer_success_supersedes_old_failure(self):
        newer = run(id=11, conclusion="success", created_at=(NOW - timedelta(hours=2)).isoformat())
        api = FakeAPI([newer, run()])
        self.assertEqual(self.recover(api), [])
        self.assertEqual(api.writes, [])

    def test_other_branch_and_pull_requests_are_ignored(self):
        newer = run(id=11, head_branch="feature", created_at=NOW.isoformat())
        self.assertEqual(retry.latest_run([run(), newer], "main")["id"], 10)
        self.assertIsNone(retry.latest_run([run(event="pull_request")], "main"))

    def test_failure_timeout_and_runner_cancellation_are_retried(self):
        for conclusion in ("failure", "timed_out", "cancelled"):
            api = FakeAPI([run(conclusion=conclusion)])
            self.assertEqual(self.recover(api), [10])
            self.assertEqual(api.writes, [10])

    def test_manual_cancellation_is_respected(self):
        api = FakeAPI([run(conclusion="cancelled")], cancelled_by_runner=False)
        self.assertEqual(self.recover(api), [])
        self.assertEqual(api.writes, [])

    def test_dry_run_never_writes(self):
        api = FakeAPI([run()])
        self.assertEqual(self.recover(api, dry_run=True), [10])
        self.assertEqual(api.writes, [])

    def test_concurrent_rerun_or_newer_run_prevents_duplicate(self):
        for current in (run(status="queued"), run(run_attempt=2), run(id=11), run(conclusion="success")):
            api = FakeAPI([run()], [current])
            self.assertEqual(self.recover(api), [])
            self.assertEqual(api.writes, [])

    def test_api_failure_in_one_region_does_not_block_other_regions(self):
        api = FakeAPI([run()])
        def runs(workflow, branch):
            if workflow == "jp.yml":
                raise RuntimeError("GitHub API GET: HTTP 500")
            return [run(id=20)] if workflow == "hk.yml" else []
        api.runs = runs
        with self.assertRaisesRegex(RuntimeError, "jp.yml"):
            self.recover(api)
        self.assertEqual(api.writes, [20])

    def test_requires_official_runner_annotation_for_cancelled_job(self):
        api = retry.GitHub("owner/repo", "test-only")
        seen = []
        def request(path, method="GET"):
            seen.append(path)
            if "/jobs?" in path:
                return {"jobs": [{"conclusion": "cancelled", "check_run_url": "https://api.github.com/repos/owner/repo/check-runs/99"}]}
            return [{"message": "The job was not acquired by Runner of type hosted even after multiple attempts"}]
        api.request = request
        self.assertTrue(api.runner_cancelled(run(conclusion="cancelled", run_attempt=2)))
        self.assertIn("/attempts/2/jobs", seen[0])
        self.assertEqual(seen[1], "/check-runs/99/annotations?per_page=100")

    def test_unrecognized_cancellation_or_external_check_url_is_not_retried(self):
        api = retry.GitHub("owner/repo", "test-only")
        for url in ("https://api.github.com/repos/other/repo/check-runs/99", "https://example.com/check-runs/99", ""):
            api.request = lambda path, method="GET": {"jobs": [{"conclusion": "cancelled", "check_run_url": url}]}
            self.assertFalse(api.runner_cancelled(run(conclusion="cancelled")))
        api.request = lambda path, method="GET": {"jobs": [{"conclusion": "cancelled", "check_run_url": "https://api.github.com/repos/owner/repo/check-runs/99"}]} if "/jobs?" in path else [{"message": "The operation was canceled."}]
        self.assertFalse(api.runner_cancelled(run(conclusion="cancelled")))


class CatchupTests(unittest.TestCase):
    def setUp(self):
        from tempfile import TemporaryDirectory
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.api = FakeAPI([])
        self.api.dispatch = lambda wf, branch: self.api.writes.append((wf, branch))

    def save(self, prefix, stamp=NOW, status="success"):
        (self.data / (prefix + "jp.status.json")).write_text(retry.json.dumps(
            {"region": "JP", "lastSuccessAt": stamp.isoformat(), "status": status}))

    def check(self, now=NOW, dry=False):
        return retry.recover_one(self.api, "jp.yml", "main", now, dry, self.data)

    def test_daily_backfill_checks_both_sources_in_local_time(self):
        self.save(retry.FEEDS[0])
        self.assertEqual(self.check(), "jp.yml")
        self.assertEqual(self.api.writes, [("jp.yml", "main")])
        self.save(retry.FEEDS[1], NOW - timedelta(hours=6))  # previous UTC date, same Tokyo day
        self.assertIsNone(self.check())
        self.save(retry.FEEDS[1], NOW - timedelta(days=1))
        self.assertTrue(self.check(dry=True))
        self.assertEqual(len(self.api.writes), 1)
        self.save(retry.FEEDS[1], status="failed")
        self.assertFalse(retry.current_day("jp", NOW, self.data))

    def test_midnight_grace_and_la_dst(self):
        for stamp in ("2026-07-02T07:19:59Z", "2026-12-02T08:19:59Z"):
            when = retry.timestamp(stamp)
            self.assertFalse(retry.catchup_due("us.yml", None, when, self.data))
            self.assertTrue(retry.catchup_due("us.yml", None, when + timedelta(seconds=1), self.data))
            self.assertFalse(retry.catchup_due("pages.yml", None, when, self.data))

    def test_guard_rechecks_run_before_dispatch(self):
        self.api.second = [run(status="queued")]
        self.assertIsNone(self.check())
        self.assertFalse(self.api.writes)
        for item in (run(conclusion="success"), run(run_attempt=3), run(updated_at=NOW.isoformat())):
            self.api.first = self.api.second = [item]
            self.assertIsNone(self.check())
        self.assertFalse(self.api.writes)

    def test_noon_probe_cannot_mask_a_missed_day(self):
        self.api.first = self.api.second = [run(display_title="HK listing recovery probe", conclusion="success")]
        self.assertEqual(self.check(), "jp.yml")

    def test_previous_day_failure_observes_cooldown(self):
        self.api.first = self.api.second = [run(created_at=(NOW - timedelta(hours=20)).isoformat(),
                                                updated_at=(NOW - timedelta(minutes=55)).isoformat())]
        self.assertIsNone(self.check())
        self.assertEqual(self.check(NOW + timedelta(minutes=5)), "jp.yml")


if __name__ == "__main__":
    unittest.main()
