"""Exercise saved-report publication through CONTROL and the stopped power supervisor."""

from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import load_workbook

from .runner_control import DispatchError, RunnerControl
from .runner_executor import DirectControl, NativeResearchRunner, RunnerExecutionError
from .runner_partial_publication import recover_drained_report
from .runner_protocol import ORDINARY_CARD_CHECKPOINTS, ProtocolError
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


class OrdinaryCardAcknowledgementTests(TestCase):
    """Run the production scheduler with a lost ACK immediately before the supplier adapter."""

    def test_unconfirmed_or_cancelled_ack_does_not_enter_or_repeat_the_supplier_adapter(self):
        """Check a missing commit, a lost reply after commit, and an acknowledged cancellation."""
        for outcome in ('not_committed', 'reply_lost', 'cancelled'):
            with self.subTest(outcome=outcome):
                self.exercise_card_ack_refusal(outcome)

    def exercise_card_ack_refusal(self, outcome):
        """Use an ordinary native acquisition and commit only through the real CONTROL handler."""
        from . import app
        from .runner_protocol import digest
        from .schemas import PositionIn
        from .search.acquisition_source_intent import components
        from .search.catalogue import identity_for_position
        from .test_catalogue_unknown import CatalogueUnknownTests

        fixture = CatalogueUnknownTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        position = PositionIn(number=7, name='Cable fixture', type_mark='ABC123', unit='м', qty=1)
        input_identity = identity_for_position(position)
        native_identity = input_identity
        if outcome == 'reply_lost':
            native_identity = replace(input_identity, descriptor='Canonical cable fixture')
            old = fixture.store.acquire_unknown(native_identity, ['s0.test'], owner='prior_fixture')
            self.assertTrue(fixture.store.finish_acquisition(old))
            fixture.store.add_alias(input_identity, native_identity, observed_identity=native_identity,
                                    source_url='https://s0.test/alias', observed_at=time(),
                                    source_title='Cable fixture')
            self.assertNotEqual(input_identity.key, native_identity.key)
        seal = digest(components(Path(__file__).parent))
        now = [time()]

        def clock():
            """Share a deterministic ownership clock with the runner."""
            return now[0]

        control = RunnerControl(fixture.root/'control', seal, clock=clock)
        with control.lifecycle_fence('fixture-vm', 'start', 'ack-start') as ticket:
            ticket.publish_intent('ack-start-intent')
            control.reconcile_lifecycle(ticket, 'running')
        request = dict(positions=[position.model_dump(mode='json')], acquisition_mode='missing_data')
        job = control.enqueue(request, 'native_card_ack_fixture_123', 'server-basic:fixture')
        claim = control.claim('fixture-runner', seal)
        client = DirectControl(control)
        action = client.action
        attempts = []

        def lose_receipt(job_id, name, token, fence, **fields):
            """Cut only the first actual admission checkpoint's acknowledgement."""
            cards = (fields.get('public_snapshot') or {}).get(ORDINARY_CARD_CHECKPOINTS, [])
            if name == 'checkpoint' and cards:
                marker, = cards
                attempts.append(marker)
                self.assertEqual((marker['job_id'], marker['fence'], marker['host']), (job, claim['fence'], 's0.test'))
                row = fields['public_snapshot']['rows'][0]
                self.assertEqual((row['catalogue_product_id'], marker['product_id']),
                                 (native_identity.key, native_identity.key))
                # The original synthetic card has a query. Its digest is bound while the URL stays private.
                self.assertIsNone(marker['url'])
                self.assertEqual(marker['url_sha256'], sha256(b'https://s0.test/card?variant=one').hexdigest())
                if outcome == 'cancelled':
                    control.cancel(job)
                if outcome != 'not_committed':
                    ack = action(job_id, name, token, fence, **fields)
                    self.assertIs(ack['persisted'], True)
                    if outcome == 'cancelled':
                        self.assertIs(ack['cancel_requested'], True)
                        return ack
                raise TimeoutError('synthetic checkpoint response lost')
            return action(job_id, name, token, fence, **fields)

        runner = NativeResearchRunner(fixture.root/'runner', client, app, clock=clock, heartbeat_seconds=1000)
        self.addCleanup(app.RESEARCH_JOBS.pop, job, None)
        self.addCleanup(app._RESEARCH_INPUTS.pop, job, None)
        with (patch('engine.search.whitelist.whitelist_hosts', return_value=['s0.test']),
              patch('engine.search.whitelist.fallback_hosts', return_value=[]),
              patch('engine.search.search_engine.search_on_sites', side_effect=fixture.search),
              patch('engine.search.catalogue_producer.capture_and_publish') as supplier,
              patch.object(client, 'action', side_effect=lose_receipt)):
            if outcome == 'cancelled':
                self.assertEqual(runner.execute(claim, seal)['state'], 'cancelled')
            else:
                with self.assertRaisesRegex(RunnerExecutionError, 'runner_card_checkpoint_unacknowledged'):
                    runner.execute(claim, seal)
            supplier.assert_not_called()
        self.assertEqual(len(attempts), 1)
        native = fixture.store.lookup(input_identity, include_history=True)
        journal = [value['card_operation'] for value in native['refresh_attempts'] if 'card_operation' in value]
        self.assertEqual([(entry['operation_id'],entry['state']) for entry in journal],
                         [(attempts[0]['operation_id'],'pending')])
        now[0] += 31
        cold = RunnerControl(fixture.root/'control', seal, clock=clock)
        saved = cold.public(job)
        self.assertEqual(saved['dispatch_state'], 'cancelled' if outcome == 'cancelled' else 'uncertain')
        self.assertEqual(saved.get(ORDINARY_CARD_CHECKPOINTS,[]), [] if outcome == 'not_committed' else attempts)
        self.assertEqual(saved['downloads'], [])
        self.assertIsNone(cold.claim('restart-fixture-runner', seal))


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

    def start_job(self, request):
        """Create and start one real CONTROL dispatch under the fixture lifecycle."""
        self.job = self.control.enqueue(request, "saved_report_test_fixture_1", "fixture")
        self.power("start", "running")
        claim = self.control.claim("runner", self.control.seal)
        self.token, self.fence = claim["lease_token"], claim["fence"]
        self.control.begin(self.job, self.token, self.fence)

    def expire(self, request=REQUEST, snapshot=None):
        """Save a checkpoint via the native API, then advance beyond its lease."""
        self.start_job(request)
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

    def test_ready_drained_research_unblocks_a_new_claim_without_reclaiming_history(self):
        """Reuse only a ready report and matching same-fence drain after STOPPED."""
        self.expire()
        self.drain_and_stop()
        before = self.original()
        self.supervisor.tick()
        self.downloads().close()
        queued = self.control.enqueue(REQUEST, "another_saved_report_test", "fixture")
        self.assertEqual(self.control.power_demand()["blockers"], 0)

        # A report tied to a different sequence cannot release the old blocker.
        with self.control.tx() as database:
            database.execute("UPDATE runner_lease_reports SET sequence=sequence+1 WHERE job=?", (self.job,))
        self.assertEqual(self.control.power_demand()["blockers"], 1)
        self.power("start", "running")
        self.assertIsNone(self.cold_control().claim("runner", self.control.seal))
        self.power("stop", "stopped")
        self.assertEqual(self.supervisor.tick()["state"], "stopped")
        with self.control.tx() as database:
            database.execute("UPDATE runner_lease_reports SET sequence=sequence-1 WHERE job=?", (self.job,))

        def start_fixture(request_id, *, deadline):
            """Provide the supervisor with a confirmed local cloud transition."""
            self.assertGreater(deadline, 0)
            with self.control.lifecycle_fence("vm-fixture", "start", request_id) as grant:
                grant.publish_intent("confirmed-restart-fixture")
                self.control.reconcile_lifecycle(grant, "running")
            return SimpleNamespace(pending=False, code="settled", state=SimpleNamespace(value="running"))

        cloud = SimpleNamespace(snapshot=StoppedCloud().snapshot, ensure_started=start_fixture)
        with patch.object(self.supervisor, "cloud", cloud):
            self.assertEqual(self.supervisor.tick(),
                             {"state": "running", "mutation_requested": True, "pending": False})
        cold = self.cold_control()
        self.assertEqual(cold.claim("runner", cold.seal)["job_id"], queued)
        self.assertEqual(self.original(), before)
        self.downloads().close()

    def test_exact_ordinary_card_checkpoint_is_visible_only_after_drained_recovery(self):
        """Recover exact and withheld-link cards without borrowing the sibling's quote status."""
        from .search.catalogue import CatalogueStore, identity_for_position

        host, url = 'shop.test', 'https://shop.test/held-card'
        sibling = 'https://shop.test/quote-only'
        protected = 'https://shop.test/private?token=fixture-only'
        observed_at = 990
        observation_id = 'd'*32
        native = CatalogueStore(self.root/'report-catalogue.sqlite3')
        identity = identity_for_position(REQUEST['positions'][0])
        admission = native.acquire_unknown(identity, [host], owner='000000000001')
        for operation, card in (('c'*32, url), ('e'*32, protected)):
            self.assertTrue(native.card_operation(admission.product_id, host, card, operation_id=operation,
                                                  acquisition=admission, evidence=dict(job_id='000000000001',
                                                  generation=admission.generation))['allowed'])
        binding = native.ordinary_card_checkpoint_product(identity, admission, owner='000000000001',
                                                          host=host, url=url, operation_id='c'*32)
        snapshot = dict(configured_hosts=[host], rows=[dict(index=0, number=7, catalogue_product_id=binding,
            source_checks=[dict(host=host, status='review', code='price_on_request',
                                observed_at=observed_at, observation_id=observation_id, product_presence='observed',
                                reason='Подтверждена цена по запросу',
                                diagnostics=[dict(code='price_on_request', url=sibling, observed_at=observed_at,
                                                  observation_id=observation_id)])])])
        exact = dict(
            version=1, job_id='000000000001', fence=1, position_index=0, position_number=7,
            generation=admission.generation, product_id=binding, operation_id='c'*32, host=host, url=url,
            url_sha256=sha256(url.encode()).hexdigest())
        snapshot[ORDINARY_CARD_CHECKPOINTS] = [
            exact,
            dict(exact,operation_id='e'*32,url=None,url_sha256=sha256(protected.encode()).hexdigest()),
        ]
        # Use the normal enqueue/claim/checkpoint calls with a fixed synthetic job ID.
        from types import SimpleNamespace

        with patch('engine.runner_control.uuid.uuid4', return_value=SimpleNamespace(hex='000000000001')):
            pending = self.expire(snapshot=snapshot)
        self.assertEqual(pending['downloads'], [])
        self.assertEqual(self.supervisor.tick()['state'], 'blocked')
        self.drain_and_stop()
        self.assertEqual(self.supervisor.tick()['state'], 'stopped')
        workbook = self.downloads()  # Also verifies that the embedded workbook is identical.
        try:
            rows = {values[9] or '': values
                    for values in workbook['Позиции × сайты'].iter_rows(min_row=2, values_only=True)
                    if values[3] == host}
            self.assertEqual(set(rows), {'', url, sibling})
            row = rows[url]
            self.assertEqual((row[6], row[9]), (None, url))
            self.assertIn('исход проверки этой карточки был неизвестен', row[11])
            self.assertEqual(rows[sibling][5], 'На карточке цена по запросу')
            self.assertNotIn('исход проверки этой карточки был неизвестен', rows[sibling][11])
            self.assertIn('Адрес карточки не показан в отчёте', rows[''][11])
        finally:
            workbook.close()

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

    def test_unbound_ordinary_checkpoint_is_refused_before_save_or_recovery(self):
        """Refuse absent and foreign native rows and changed selectors on a retained operation."""
        from .runner_protocol import command
        from .runner_saved_reports import build_lease_loss_reports
        from .search.catalogue import CatalogueStore, identity_for_position

        self.start_job(REQUEST)
        host, url = 'shop.test', 'https://shop.test/held-card'
        native = CatalogueStore(self.root/'rejected-catalogue.sqlite3')
        identity = identity_for_position(REQUEST['positions'][0])
        admission = native.acquire_unknown(identity, [host], owner=self.job)
        operation = 'c'*32
        self.assertTrue(native.card_operation(admission.product_id, host, url, operation_id=operation,
                                              acquisition=admission, evidence=dict(job_id=self.job,
                                              generation=admission.generation))['allowed'])
        binding = native.ordinary_card_checkpoint_product(identity, admission, owner=self.job,
                                                          host=host, url=url, operation_id=operation)
        marker = dict(version=1, job_id=self.job, fence=self.fence, position_index=0, position_number=7,
                      generation=admission.generation, product_id=binding, operation_id=operation, host=host,
                      url=url, url_sha256=sha256(url.encode()).hexdigest())
        row = dict(index=0, number=7, catalogue_product_id=binding)
        snapshot = dict(job_id=self.job, status='running', rows=[row], configured_hosts=[host],
                        ordinary_card_checkpoints=[marker])
        self.assertIs(self.control.checkpoint(self.job,self.token,self.fence,1,snapshot)['persisted'], True)
        original = self.original()
        for invalid_row in (None, dict(index=0,number=7), dict(row,catalogue_product_id=''), dict(row,catalogue_product_id='b'*64)):
            with self.subTest(row=invalid_row):
                bad_snapshot = dict(snapshot, rows=[invalid_row])
                with self.assertRaisesRegex(ProtocolError, 'runner_card_checkpoint_invalid'):
                    self.control.checkpoint(self.job,self.token,self.fence,2,bad_snapshot)
                with self.assertRaisesRegex(ProtocolError, 'runner_card_checkpoint_invalid'):
                    build_lease_loss_reports(REQUEST,bad_snapshot,fence=self.fence)
        sibling = 'https://shop.test/sibling'
        for changed in (dict(marker,generation=marker['generation']+1),
                        dict(marker,url=sibling,url_sha256=sha256(sibling.encode()).hexdigest())):
            with self.subTest(marker=changed):
                with self.assertRaisesRegex(ProtocolError, 'runner_card_checkpoint_invalid'):
                    self.control.checkpoint(self.job,self.token,self.fence,2,
                                            dict(snapshot,ordinary_card_checkpoints=[changed]))
        with self.assertRaisesRegex(ProtocolError, 'runner_card_checkpoint_invalid'):
            self.control.checkpoint(self.job,self.token,self.fence,2,dict(
                snapshot,ordinary_card_checkpoints=[marker,dict(marker,operation_id='e'*32)]))
        own_source = dict(reader='native_pdf', cells=dict(
            name='Fixture', number='7', maker='Графтио', model='ABC123'))
        for inactive in (dict(REQUEST,acquisition_mode='catalogue_read'),
                         dict(REQUEST,positions=[dict(REQUEST['positions'][0],is_unique=True)]),
                         dict(REQUEST,positions=[dict(REQUEST['positions'][0],source_evidence=own_source)])):
            with self.subTest(request=inactive):
                with self.assertRaisesRegex(ProtocolError, 'runner_card_checkpoint_invalid'):
                    build_lease_loss_reports(command(inactive),snapshot,fence=self.fence)
        self.assertEqual(self.original(), original)
        # Replay an old persisted snapshot shape which would have slipped through the prior validator.
        with self.control.tx() as database:
            database.execute('UPDATE dispatch SET snapshot=? WHERE id=?',(json.dumps(bad_snapshot),self.job))
        self.now += 31
        self.control.public(self.job)
        self.drain_and_stop()
        self.supervisor.tick()
        result = self.cold_control().public(self.job)
        self.assertEqual((result['recovered_report_status'],result['downloads']), ('unavailable',[]))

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
