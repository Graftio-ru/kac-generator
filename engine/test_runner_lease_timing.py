"""Exercise independent renewal and progress with the real disposable CONTROL store."""

import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
import time
from types import SimpleNamespace
from urllib.error import HTTPError

from .runner_control import DispatchError, RunnerControl
from .runner_executor import DirectControl, NativeResearchRunner
from .supplier_methods import bind_remote


class RunnerLeaseTimingTests(unittest.TestCase):
    """Verify that slow progress leaves a live lease, while actual expiry still refuses writes."""

    def setUp(self):
        """Start one clean, owned research job without invoking any supplier."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.addCleanup(bind_remote, None)
        self.root = Path(temporary.name)
        self.now = 10_000.0
        self.seal = "f" * 64
        self.control = RunnerControl(self.root / "control", self.seal, clock=lambda: self.now)
        with self.control.lifecycle_fence("fixture-runner", "start", "test-start") as grant:
            grant.publish_intent("fixture-intent")
            self.control.reconcile_lifecycle(grant, "running")
        request = {
            "positions": [{"number": 55, "name": "Угол", "type_mark": "36785KZL", "unit": "шт", "qty": 1}],
            "acquisition_mode": "missing_data",
        }
        self.job = self.control.enqueue(request, "test-independent-renewal", "test-actor")
        self.claim = self.control.claim("fixture-runner", self.seal)
        self.jobs = {}
        self.finished = False

    def start(self, positions, *, acquisition_mode, _runner_job_id):
        """Provide the native cancellation slot without external work."""
        self.assertEqual(acquisition_mode, "missing_data")
        self.assertEqual(positions[0].number, 55)
        self.jobs[_runner_job_id] = {"cancel_requested": False}

    def project(self, job):
        """Return one deterministic, already-observed price."""
        return {
            "job_id": job,
            "status": "error" if self.finished else "running",
            "rows": [{"number": 55, "offers": [{"listed_price_with_vat": 100}]}],
        }

    def runner(self, client, acquire, project=None):
        """Wire an actual runner to in-process transport and a controlled native source."""
        native = SimpleNamespace(
            RESEARCH_JOBS=self.jobs,
            _start_research_job=self.start,
            _run_research_job=acquire,
            _research_store=lambda: SimpleNamespace(public=project or self.project),
        )
        return NativeResearchRunner(self.root / "runner", client, native,
                                    clock=lambda: self.now, heartbeat_seconds=0.02)

    def proof_and_snapshot(self):
        """Read only the test job's ordering and active lease from its persistent store."""
        with sqlite3.connect(self.control.path) as handle:
            return handle.execute("SELECT sequence,lease FROM dispatch WHERE id=?", (self.job,)).fetchone()

    def test_renewal_continues_with_checkpoint_blocked_for_45_job_seconds(self):
        """Renew nine times while one checkpoint is held outside CONTROL's write transaction."""
        entered = threading.Event()
        release = threading.Event()
        checkpoint_saved = threading.Event()
        renewed = threading.Condition()
        fixture = self
        renewals = []
        checkpoint_attempts = []

        class HeldCheckpoint(DirectControl):
            """Hold the first real checkpoint call while allowing independent renewals."""

            def action(self, job, action, token, fence, **fields):
                """Record ordered acknowledgments and block the first progress RPC only."""
                if action == "checkpoint":
                    checkpoint_attempts.append(fields["sequence"])
                    fixture.assertFalse(fields["renew_lease"])
                    if fields["sequence"] == 1:
                        entered.set()
                        fixture.assertTrue(release.wait(5))
                result = super().action(job, action, token, fence, **fields)
                if action == "renew":
                    with renewed:
                        renewals.append((fields["sequence"], fixture.now))
                        renewed.notify_all()
                if action == "checkpoint":
                    checkpoint_saved.set()
                return result

        def acquire(job):
            """Advance 45 seconds in five-second steps while the progress lane stays blocked."""
            try:
                self.assertTrue(entered.wait(4))
                self.assertEqual(self.proof_and_snapshot()[0], -1)
                started = self.now
                for _ in range(9):
                    with renewed:
                        self.now += 5
                        target = self.now
                        self.assertTrue(renewed.wait_for(lambda: renewals and renewals[-1][1] == target, 2))
                self.assertEqual(self.now - started, 45)
                self.assertGreater(self.proof_and_snapshot()[1], self.now)
                self.assertFalse(self.jobs[job]["cancel_requested"])
                self.assertEqual(checkpoint_attempts, [1])
            finally:
                release.set()
            self.assertTrue(checkpoint_saved.wait(4))
            self.finished = True

        result = self.runner(HeldCheckpoint(self.control), acquire).execute(self.claim, self.seal)
        self.assertEqual(result["state"], "error")
        state = self.control.public(self.job)
        self.assertEqual(state["rows"][0]["offers"][0]["listed_price_with_vat"], 100)
        self.assertEqual([sequence for sequence, _ in renewals], list(range(1, len(renewals) + 1)))

    def test_expired_renewal_remains_uncertain_and_is_never_reclaimed(self):
        """Lose the lease once, then prove the local diagnostic and saved quote survive."""
        saved = threading.Event()
        refused = threading.Event()
        fixture = self

        class ObserveExpiry(DirectControl):
            """Record the progress commit and expose a real fence refusal as HTTP 409."""

            def action(self, job, action, token, fence, **fields):
                """Mirror the native request and record only the injected expiry boundary."""
                if action == "checkpoint" and fields["sequence"] > 1:
                    fixture.assertTrue(refused.wait(4))
                    return {"persisted": True}
                try:
                    result = super().action(job, action, token, fence, **fields)
                except DispatchError:
                    if action == "renew":
                        refused.set()
                    raise HTTPError("https://private.invalid", 409, "private-marker", None, None) from None
                if action == "checkpoint":
                    saved.set()
                return result

        def acquire(job):
            """Wait for a saved price and advance time past the last confirmed lease."""
            self.assertTrue(saved.wait(4))
            self.now = self.proof_and_snapshot()[1] + 1
            self.assertTrue(refused.wait(4))
            self.finished = True

        runner = self.runner(ObserveExpiry(self.control), acquire)
        with self.assertRaises(HTTPError):
            runner.execute(self.claim, self.seal)
        with sqlite3.connect(runner.path) as connection:
            state, raw = connection.execute("SELECT state,ack FROM executions WHERE job=?", (self.job,)).fetchone()
        self.assertEqual(state, "uncertain")
        diagnostic = json.loads(raw)
        self.assertNotIn("private", raw)
        self.assertEqual(diagnostic["first_control_failure"]["stage"], "heartbeat_rpc")
        self.assertEqual(diagnostic["first_control_failure"]["http_status"], 409)
        self.assertIn("failed", diagnostic["first_control_failure"]["heartbeat_timing"])
        state = self.control.public(self.job)
        self.assertEqual(state["dispatch_state"], "uncertain")
        self.assertEqual(state["rows"][0]["offers"][0]["listed_price_with_vat"], 100)
        self.assertEqual(state["downloads"], [])
        self.assertIsNone(self.control.claim("another-runner", self.seal))

    def test_definite_checkpoint_refusal_stops_native_work_before_next_renewal(self):
        """Latch a control refusal without waiting for another heartbeat."""
        checkpoint_entered = threading.Event()
        release_renewal = threading.Event()
        attempts = []
        fixture = self

        class RefusedCheckpoint(DirectControl):
            """Keep renewal pending while an independent progress request loses its fence."""

            def action(self, job, action, token, fence, **fields):
                """Return a definite refusal for the checkpoint currently in flight."""
                if action == "renew" and not checkpoint_entered.is_set():
                    fixture.assertTrue(release_renewal.wait(4))
                if action == "checkpoint":
                    attempts.append(fields["sequence"])
                    checkpoint_entered.set()
                    with sqlite3.connect(fixture.control.path) as connection:
                        connection.execute("UPDATE dispatch SET state='uncertain' WHERE id=?", (job,))
                    return super().action(job, action, token, fence, **fields)
                return super().action(job, action, token, fence, **fields)

        def acquire(job):
            """Require the cancellation flag while the renewal lane is still stalled."""
            try:
                fixture.assertTrue(checkpoint_entered.wait(4))
                deadline = time.monotonic() + 3
                while not fixture.jobs[job]["cancel_requested"] and time.monotonic() < deadline:
                    time.sleep(0.002)
                fixture.assertTrue(fixture.jobs[job]["cancel_requested"])
            finally:
                release_renewal.set()
            fixture.finished = True

        with self.assertRaisesRegex(DispatchError, "runner_fence_lost"):
            self.runner(RefusedCheckpoint(self.control), acquire).execute(self.claim, self.seal)
        self.assertEqual(attempts, [1])
        self.assertEqual(self.control.public(self.job)["dispatch_state"], "uncertain")
        self.assertIsNone(self.control.claim("another-runner", self.seal))

    def test_intermediate_checkpoint_lost_ack_does_not_replay_or_stop_renewal(self):
        """Keep renewing after a committed progress save loses its reply."""
        checkpoint_calls = []
        saved = threading.Event()
        renewed_after_loss = threading.Event()
        fixture = self

        class MissingProgressAck(DirectControl):
            """Persist one snapshot, then omit its response without touching ownership."""

            def action(self, job, action, token, fence, **fields):
                """Forward exactly one write and observe the next successful renewal."""
                result = super().action(job, action, token, fence, **fields)
                if action == "checkpoint":
                    checkpoint_calls.append(fields["sequence"])
                    saved.set()
                    raise TimeoutError("fixture response lost after commit")
                if action == "renew" and saved.is_set():
                    renewed_after_loss.set()
                return result

        def acquire(job):
            """Continue native execution after a confirmed post-failure renewal."""
            fixture.assertTrue(renewed_after_loss.wait(4))
            fixture.assertFalse(fixture.jobs[job]["cancel_requested"])
            fixture.finished = True

        runner = self.runner(MissingProgressAck(self.control), acquire)
        result = runner.execute(self.claim, self.seal)
        self.assertEqual(result["state"], "error")
        self.assertEqual(checkpoint_calls, [1])
        state = self.control.public(self.job)
        self.assertEqual(state["first_control_failure"]["stage"], "checkpoint_rpc")
        self.assertEqual(state["rows"][0]["offers"][0]["listed_price_with_vat"], 100)
        self.assertIsNone(self.control.claim("another-runner", self.seal))

    def test_checkpoint_does_not_renew_or_share_sequence(self):
        """Verify isolated monotonic counters and fence checks in the same durable store."""
        token = self.claim["lease_token"]
        fence = self.claim["fence"]
        self.control.begin(self.job, token, fence)
        self.control.renew(self.job, token, fence, 1)
        _, due = self.proof_and_snapshot()
        self.now += 20
        self.control.checkpoint(self.job, token, fence, 1, self.project(self.job), renew_lease=False)
        self.assertEqual(self.proof_and_snapshot(), (1, due))
        self.control.renew(self.job, token, fence, 2)
        self.assertEqual(self.proof_and_snapshot(), (1, self.now + 30))
        with self.assertRaisesRegex(DispatchError, "runner_sequence_invalid"):
            self.control.renew(self.job, token, fence, 2)
        with self.assertRaisesRegex(DispatchError, "runner_sequence_invalid"):
            self.control.checkpoint(self.job, token, fence, 1, self.project(self.job), renew_lease=False)
        with self.assertRaisesRegex(DispatchError, "runner_fence_lost"):
            self.control.renew(self.job, token, fence + 1, 3)
        self.assertTrue(self.control.cancel(self.job)["cancel_requested"])
        self.assertTrue(self.control.renew(self.job, token, fence, 3)["cancel_requested"])
        self.now = self.claim["deadline"]
        with self.assertRaisesRegex(DispatchError, "runner_fence_lost"):
            self.control.renew(self.job, token, fence, 4)
