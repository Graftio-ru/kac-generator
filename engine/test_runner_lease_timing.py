"""Verify bounded runner timing evidence with a real, disposable CONTROL store."""

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

from .runner_control import DispatchError, RunnerControl
from .runner_executor import DirectControl, NativeResearchRunner
from .supplier_methods import bind_remote


FIXTURE_PAUSE_SECONDS = 0.025


class RunnerLeaseTimingTests(unittest.TestCase):
    """Inject a lease gap on either side of a saved checkpoint."""

    def run_interrupted_job(self, *, delay_during_snapshot, expire=True):
        """Run a local job with a timed lease gap or one recoverable channel refusal."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        wall = [10_000.0]
        seal = "f" * 64
        control = RunnerControl(root / "control", seal, clock=lambda: wall[0])
        with control.lifecycle_fence("fixture-runner", "start", "test-start") as grant:
            grant.publish_intent("fixture-intent")
            control.reconcile_lifecycle(grant, "running")
        request = {
            "positions": [{"number": 55, "name": "Угол", "type_mark": "36785KZL", "unit": "шт", "qty": 1}],
            "acquisition_mode": "missing_data",
        }
        job = control.enqueue(request, "test-runner-lease-timing", "test-actor")
        claim = control.claim("fixture-runner", seal)
        journal = root / "runner" / "executions.sqlite3"
        jobs = {}
        project_count = 0
        native_finished = False

        class LocalClient(DirectControl):
            """Map CONTROL refusals as HTTP would, with one simulated post-checkpoint gap."""

            def action(self, job_id, action, token, fence, **fields):
                """Use native sequencing and expiry for every action."""
                if not expire and action == "heartbeat" and fields["sequence"] == 3:
                    raise HTTPError("https://private.invalid", 409, "private-marker", None, None)
                try:
                    result = super().action(job_id, action, token, fence, **fields)
                except DispatchError:
                    raise HTTPError("https://private.invalid", 409, "private-marker", None, None) from None
                if action == "checkpoint" and not delay_during_snapshot:
                    time.sleep(FIXTURE_PAUSE_SECONDS)
                    if expire:
                        wall[0] += 46
                return result

        def start(_positions, *, acquisition_mode, _runner_job_id):
            """Register the job so the runner can cancel the synchronous acquisition."""
            self.assertEqual(acquisition_mode, "missing_data")
            jobs[_runner_job_id] = {"cancel_requested": False}

        def project(job_id):
            """Supply a saved row, advancing wall time once during the second read."""
            nonlocal project_count
            project_count += 1
            if delay_during_snapshot and project_count == 2:
                time.sleep(FIXTURE_PAUSE_SECONDS)
                wall[0] += 46
            return {
                "job_id": job_id,
                "status": "error" if native_finished else "running",
                "rows": [{"number": 55, "offers": [{"listed_price_with_vat": 100}]}],
            }

        def read_journal():
            """Read the current runner execution receipt from the disposable journal."""
            with sqlite3.connect(journal) as handle:
                state, receipt = handle.execute(
                    "SELECT state,ack FROM executions WHERE job=?", (job,)
                ).fetchone()
            return state, json.loads(receipt) if receipt else {}

        def acquire(_job_id):
            """Wait for the heartbeat's durable failure before entering terminal ownership."""
            nonlocal native_finished
            wait_until = time.monotonic() + 3
            while time.monotonic() < wait_until:
                _, receipt = read_journal()
                if "first_control_failure" in receipt:
                    native_finished = True
                    return
                time.sleep(0.002)
            self.fail("heartbeat refusal never reached the local journal")

        native = SimpleNamespace(
            RESEARCH_JOBS=jobs, _start_research_job=start, _run_research_job=acquire,
            _research_store=lambda: SimpleNamespace(public=project),
        )
        runner = NativeResearchRunner(root / "runner", LocalClient(control), native,
                                      clock=lambda: wall[0], heartbeat_seconds=0.015)
        self.addCleanup(bind_remote, None)
        if expire:
            with self.assertRaises(HTTPError):
                runner.execute(claim, seal)
        else:
            self.assertEqual(runner.execute(claim, seal)["state"], "error")

        state, failure = read_journal()
        self.assertNotIn("private", json.dumps(failure))
        public = control.public(job)
        if expire:
            self.assertEqual(state, "uncertain")
            self.assertEqual(failure["first_finalization_error"]["phase"], "terminal_ownership")
            self.assertEqual(public["dispatch_state"], "uncertain")
        else:
            self.assertEqual((state, public["dispatch_state"]), ("acknowledged", "error"))
            public_failure = public["first_control_failure"]
            self.assertEqual(public_failure, {
                key: value for key, value in failure["first_control_failure"].items()
                if key != "heartbeat_timing"
            })
        self.assertEqual(public["rows"][0]["offers"], [{"listed_price_with_vat": 100}])
        self.assertEqual(public["downloads"], [])
        self.assertIsNone(control.claim("another-runner", seal))
        return failure["first_control_failure"]

    def test_heartbeat_refusal_keeps_previous_checkpoint_and_failed_call(self):
        """The prior ACK and the next attempted renewal survive the terminal refusal."""
        first = self.run_interrupted_job(delay_during_snapshot=False)
        self.assertEqual((first["stage"], first["http_status"]), ("heartbeat_rpc", 409))
        timing = first["heartbeat_timing"]
        self.assertEqual(timing["fence"], 1)
        self.assertEqual(timing["origin_wall"], 10_000.0)
        previous, failed = timing["previous"], timing["failed"]
        self.assertEqual((previous["heartbeat_sequence"], previous["checkpoint_sequence"]), (1, 2))
        self.assertEqual(failed["heartbeat_sequence"], 3)
        self.assertNotIn("heartbeat_returned_ms", failed)
        self.assertNotIn("checkpoint_sequence", failed)
        self.assertGreaterEqual(previous["checkpoint_returned_ms"] - previous["checkpoint_started_ms"], 20)
        ordered = [previous["checkpoint_returned_ms"], failed["due_ms"],
                   failed["woke_ms"], failed["heartbeat_started_ms"], failed["failed_ms"]]
        self.assertEqual(ordered, sorted(ordered))

    def test_checkpoint_refusal_separates_snapshot_from_client_call(self):
        """A completed snapshot and a refused checkpoint have distinct timing fields."""
        first = self.run_interrupted_job(delay_during_snapshot=True)
        self.assertEqual((first["stage"], first["http_status"]), ("checkpoint_rpc", 409))
        failed = first["heartbeat_timing"]["failed"]
        self.assertEqual((failed["heartbeat_sequence"], failed["checkpoint_sequence"]), (3, 4))
        self.assertNotIn("checkpoint_returned_ms", failed)
        self.assertGreaterEqual(failed["snapshot_returned_ms"] - failed["snapshot_started_ms"], 20)
        ordered = [failed["heartbeat_started_ms"], failed["heartbeat_returned_ms"],
                   failed["snapshot_started_ms"], failed["snapshot_returned_ms"],
                   failed["checkpoint_started_ms"], failed["failed_ms"]]
        self.assertEqual(ordered, sorted(ordered))

    def test_terminal_error_keeps_timing_in_the_runner_journal_only(self):
        """An acknowledged same-fence error exposes the old public diagnostic shape."""
        first = self.run_interrupted_job(delay_during_snapshot=False, expire=False)
        self.assertEqual((first["stage"], first["http_status"]), ("heartbeat_rpc", 409))
        self.assertEqual(first["heartbeat_timing"]["failed"]["heartbeat_sequence"], 3)
