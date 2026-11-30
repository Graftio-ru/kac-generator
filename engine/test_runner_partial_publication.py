"""Exercise saved-report publication through CONTROL and the stopped power supervisor."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import load_workbook

from .runner_control import DispatchError, RunnerControl
from .runner_partial_publication import recover_drained_report
from .runner_service import PowerSupervisor, ServiceJournal


REQUEST = {
    "positions": [{"number": 7, "name": "Fixture", "type_mark": "ABC123", "qty": 1, "unit": "шт"}],
    "acquisition_mode": "missing_data",
}


class StoppedCloud:
    """Supply only the local cloud journal; no provider methods are available."""

    def snapshot(self):
        """Return a settled journal with no pending cloud mutation."""
        return {"pending": None}


class DrainedReportTests(TestCase):
    """Use real dispatch transactions, lifecycle fences and native workbook builders."""

    def setUp(self):
        """Start an owned job on an isolated CONTROL database."""
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = 1000
        self.control = self.cold_control()
        self.journal = ServiceJournal(self.root / "power.sqlite3")
        self.supervisor = PowerSupervisor(
            self.control, StoppedCloud(), self.journal, enabled=True,
            recover_reports=recover_drained_report,
        )

    def clock(self):
        """Read the explicit lease timeline for this test."""
        return self.now

    def cold_control(self):
        """Reopen the durable store without reusing an application object."""
        return RunnerControl(self.root / "control", "a" * 64, clock=self.clock, lease_seconds=30)

    def power(self, action, state):
        """Record a simulated confirmed cloud transition with the real lifecycle fence."""
        with self.control.lifecycle_fence("vm-fixture", action, f"test-{action}") as grant:
            grant.publish_intent(f"intent-{action}")
            self.control.reconcile_lifecycle(grant, state)

    def expire(self, request=REQUEST, snapshot=None):
        """Save a checkpoint via the native API, then advance beyond its lease."""
        self.job = self.control.enqueue(request, "saved_report_test_fixture_1", "fixture")
        self.power("start", "running")
        claim = self.control.claim("runner", self.control.seal)
        self.token, self.fence = claim["lease_token"], claim["fence"]
        self.control.begin(self.job, self.token, self.fence)
        if snapshot is None:
            snapshot = {"rows": [{"index": 0, "number": 7}]}
        self.control.checkpoint(
            self.job, self.token, self.fence, 1, dict(snapshot, job_id=self.job, status="running")
        )
        self.now += 31
        return self.control.public(self.job)

    def drain_and_stop(self):
        """Persist proof from the original owner before observing STOPPED."""
        self.control.record_drained_work(self.job, self.token, self.fence)
        self.power("stop", "stopped")

    def original(self):
        """Read immutable execution columns for a before/after comparison."""
        with self.control.tx() as database:
            return tuple(database.execute(
                "SELECT input,request_sha,snapshot,state,outcome,fence,sequence,lease,deadline,cancel "
                "FROM dispatch WHERE id=?", (self.job,),
            ).fetchone())

    def downloads(self):
        """Open both cold registered downloads and verify nested workbook identity."""
        cold = self.cold_control()
        result = cold.public(self.job)
        self.assertEqual(result["recovered_report_status"], "ready")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["dispatch_state"], "uncertain")
        self.assertTrue(result["partial"])
        self.assertFalse(result["business_complete"])
        self.assertFalse(result["report_unavailable"])
        blobs = []
        for entry in result["downloads"]:
            path, stored = cold.artifact(self.job, entry["sha256"])
            self.assertEqual(stored, entry)
            raw = path.read_bytes()
            self.assertEqual(sha256(raw).hexdigest(), entry["sha256"])
            blobs.append(raw)
        self.assertEqual(len(blobs), 2)
        with ZipFile(BytesIO(blobs[1])) as archive:
            self.assertIsNone(archive.testzip())
            names = [name for name in archive.namelist() if name.endswith(".xlsx")]
            self.assertEqual(len(names), 1)
            self.assertEqual(archive.read(names[0]), blobs[0])
        return load_workbook(BytesIO(blobs[0]), read_only=True)

    def test_waits_for_bound_drain_and_stop_then_delivers_once(self):
        """The recovery delivers two real downloads without opening a new claim."""
        pending = self.expire()
        self.assertEqual(pending["recovered_report_status"], "pending")
        before = self.original()
        self.assertEqual(self.supervisor.tick()["state"], "blocked")
        with self.assertRaisesRegex(DispatchError, "runner_drained_proof_refused"):
            self.control.record_drained_work(self.job, self.token, self.fence + 1)
        self.control.record_drained_work(self.job, self.token, self.fence)
        recover_drained_report(self.control)
        self.assertEqual(self.control.public(self.job)["downloads"], [])
        self.power("stop", "stopped")
        self.assertEqual(self.supervisor.tick()["state"], "stopped")
        workbook = self.downloads()
        try:
            self.assertIn("Предложения", workbook.sheetnames)
            self.assertTrue(any("выполнение задания на рабочем узле не подтверждено" in value.lower()
                                for sheet in workbook for row in sheet.values for value in row
                                if isinstance(value, str)))
        finally:
            workbook.close()
        with patch("engine.runner_saved_reports.build_lease_loss_reports") as builder:
            self.supervisor.tick()
            builder.assert_not_called()
        self.assertEqual(self.original(), before)
        self.assertIsNone(self.cold_control().claim("runner", self.control.seal))

    def test_cancel_between_build_and_publish_refuses_downloads(self):
        """Recheck the same snapshot and cancellation after building the pair."""
        from .runner_saved_reports import build_lease_loss_reports

        self.expire()
        self.drain_and_stop()

        def cancel_after_build(request, snapshot):
            """Race an operator cancellation against successful local generation."""
            files = build_lease_loss_reports(request, snapshot)
            self.control.cancel(self.job)
            return files

        with patch("engine.runner_saved_reports.build_lease_loss_reports", side_effect=cancel_after_build):
            self.supervisor.tick()
        result = self.cold_control().public(self.job)
        self.assertEqual(result["downloads"], [])
        self.assertTrue(result["cancel_requested"])
        self.assertNotIn("recovered_report_status", result)

    def test_rejects_checkpoint_with_wrong_row_binding(self):
        """No report or success marker is published for a mismatched snapshot."""
        self.expire(snapshot={"rows": [{"index": 0, "number": 8}]})
        self.drain_and_stop()
        self.supervisor.tick()
        result = self.cold_control().public(self.job)
        self.assertEqual(result["recovered_report_status"], "unavailable")
        self.assertTrue(result["report_unavailable"])
        self.assertEqual(result["downloads"], [])


    def test_second_file_failure_never_registers_half_a_pair(self):
        """A failed second write rolls back the manifest; the next tick can publish once."""
        from .runner_partial_publication import _write_file

        self.expire()
        self.drain_and_stop()
        writes = 0

        def fail_second_write(folder, checksum, raw):
            """Let the first file commit to disk before simulating the second write error."""
            nonlocal writes
            writes += 1
            if writes == 2:
                raise OSError("test-injected write failure")
            return _write_file(folder, checksum, raw)

        with patch("engine.runner_partial_publication._write_file", side_effect=fail_second_write):
            with self.assertRaises(OSError):
                self.supervisor.tick()
        cold = self.cold_control()
        result = cold.public(self.job)
        self.assertEqual(result["recovered_report_status"], "pending")
        self.assertEqual(result["downloads"], [])
        self.assertEqual(list((self.control.root / "artifacts" / self.job).iterdir()), [])
        self.supervisor.tick()
        self.downloads().close()
