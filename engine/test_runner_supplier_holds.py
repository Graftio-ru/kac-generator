"""Drain a real native supplier hold before saving or publishing any partial report."""
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
import unittest
import time
from unittest.mock import patch
from zipfile import ZipFile

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from . import app
from .browser import SupplierHttpRepresentation
from .runner_control import DispatchError, RunnerControl
from .runner_executor import DirectControl, NativeResearchRunner, RESEARCH_FINALIZATION_SECONDS, RunnerExecutionError
from .runner_protocol import digest
from .search import acquisition_scheduler, catalogue_producer
from .search.acquisition_lease import AcquisitionLeaseKeeper
from .search.acquisition_source_intent import components
from .search.catalogue import identity_for_position
from . import test_catalogue_supplier_defer as supplier_fixture

BOOK = 'supplier-research-summary.xlsx'
BUNDLE = 'supplier-research-package.zip'
SUPPLIER_HOLD_REPORT = 'supplier_checks_deferred'
SUPPLIER_HOLD_REASON = 'Проверки поставщиков отложены; показаны сохранённые результаты'


class RunnerSupplierHoldTests(unittest.TestCase):
    """Keep actual scheduler, stores, report builders and CONTROL fences in the exercise."""

    def exercise(self, *, priced=False, fault=None):
        """Use real supplier cooldown, with synthetic network and optional forced control failures."""
        fixture = supplier_fixture.CatalogueSupplierDeferTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        position = fixture.position
        store = fixture.f.store
        fixture.cooldown('s0.test')
        seal = digest(components(Path(__file__).parent))
        now = [time.time()]

        def clock():
            """Share a deterministic clock between CONTROL lease and executor authority."""
            return now[0]

        control = RunnerControl(fixture.f.root/'control', seal, clock=clock,
                                lease_seconds=1800 if fault=='reserve' else 30)
        vm = 'fixture-vm'
        with control.lifecycle_fence(vm, 'start', 'test-start') as ticket:
            ticket.publish_intent('test-start-intent')
            control.reconcile_lifecycle(ticket, 'running')
        request = {'acquisition_mode':'missing_data','positions':[position.model_dump(mode='json')]}
        job = control.enqueue(request, 'supplier_hold_fixture_123', 'server-basic:fixture')
        self.addCleanup(app.RESEARCH_JOBS.pop, job, None)
        self.addCleanup(app._RESEARCH_INPUTS.pop, job, None)
        claim = control.claim('fixture-runner', seal)
        client = DirectControl(control)
        runner = NativeResearchRunner(fixture.f.root/'runner', client, app,
                                      clock=clock,heartbeat_seconds=10000)
        real_capture = catalogue_producer.capture_and_publish
        schedule = acquisition_scheduler.run_products
        release = AcquisitionLeaseKeeper.release
        finish = store.finish_acquisition
        action = client.action
        calls = []

        def capture(*args, **kwargs):
            """Produce one independently saved raw quote on the healthy test host."""
            if priced and args[3] == 'https://s8.test/card':
                return fixture.f.capture(*args, **kwargs)
            return real_capture(*args, **kwargs)

        def scoped_release(keeper, admission):
            """Leave a genuine parked lease but withhold its positive acknowledgement."""
            settled = release(keeper, admission)
            return False if fault == 'missing-hold-proof' else settled

        def scheduler(products, **kwargs):
            """Keep the original scheduler and inject a distinct unresolved hold afterwards."""
            result = schedule(products, **kwargs)
            if fault == 'mixed-hold':
                app.RESEARCH_JOBS[job]['catalogue_awaiting_products'].append('other-product')
            if fault == 'provider-hold':
                app.RESEARCH_JOBS[job]['awaiting_provider'] = True
            if fault == 'reserve':
                now[0] = claim['deadline'] - RESEARCH_FINALIZATION_SECONDS
            return result

        def finish_owned(admission, **kwargs):
            """Make the original catalogue owner refuse the one parked-lease cleanup."""
            if fault=='cleanup-unconfirmed' and kwargs.get('error')==SUPPLIER_HOLD_REASON:
                return False
            return finish(admission,**kwargs)

        def track(job_id, name, token, fence, **kwargs):
            """Inject a CONTROL race while retaining real persistence for each normal RPC."""
            calls.append(name)
            snapshot = kwargs.get('public_snapshot') or {}
            scoped = snapshot.get('finalization_reason') == SUPPLIER_HOLD_REPORT
            if scoped and name == 'checkpoint' and fault == 'lease-lost':
                now[0] += 31
            if scoped and name == 'checkpoint' and fault == 'cancel-before-report':
                control.cancel(job)
            if scoped and name == 'complete' and fault == 'late-cancel':
                control.cancel(job)
            if scoped and name == 'complete' and fault == 'changed-checkpoint':
                kwargs['public_snapshot'] = dict(snapshot, rows=[])
            if scoped and name == 'complete' and fault == 'half-manifest':
                kwargs['manifest'] = kwargs['manifest'][:1]
            return action(job_id, name, token, fence, **kwargs)

        with ExitStack() as patches:
            for context in (
                patch('engine.search.whitelist.whitelist_hosts', return_value=fixture.f.hosts),
                patch('engine.search.search_engine.search_on_sites', side_effect=fixture.discovery),
                patch.object(catalogue_producer, 'capture_and_publish', side_effect=capture),
                patch('engine.search.agent.supplier_http_get',
                      side_effect=SupplierHttpRepresentation('Fixture requires browser capture')),
                patch('engine.search.agent._capture_rendered_card', return_value=None),
                patch.object(AcquisitionLeaseKeeper, 'release', scoped_release),
                patch.object(store, 'finish_acquisition', side_effect=finish_owned),
                patch.object(acquisition_scheduler, 'run_products', side_effect=scheduler),
                patch.object(client, 'action', side_effect=track),
                patch.object(app, '_catalogue_export_snapshot', side_effect=AssertionError('current projection')),
            ):
                patches.enter_context(context)
            rejects = {
                'missing-hold-proof':(RunnerExecutionError,'runner_native_unsettled'),
                'mixed-hold':(RunnerExecutionError,'runner_native_unsettled'),
                'provider-hold':(RunnerExecutionError,'runner_native_unsettled'),
                'lease-lost':(DispatchError,'runner_fence_lost'),
                'late-cancel':(DispatchError,'runner_cancelled'),
                'changed-checkpoint':(DispatchError,'runner_supplier_report_checkpoint_invalid'),
                'half-manifest':(DispatchError,'runner_supplier_report_checkpoint_invalid'),
            }
            if fault in rejects:
                error, reason = rejects[fault]
                with self.assertRaisesRegex(error, reason):
                    runner.execute(claim, seal)
            else:
                result = runner.execute(claim, seal)
                self.assertEqual(result['state'],'cancelled' if fault=='reserve' else 'error')
        state = control.public(job)
        self.assertEqual(calls.count('begin'),1)
        self.assertNotIn('_drained_supplier_holds',state)
        self.assertNotIn('_runner_owned_research',state)
        if fault is None:
            self.assertEqual(calls.count('complete'),1)
            self.assertEqual(store.lookup(identity_for_position(position))['acquisition']['status'],'failed')
        return app._research_store().public(job), control, state

    def check_books(self, control, state, *, priced):
        """Read standalone and ZIP workbook bytes through the real cold CONTROL HTTP routes."""
        job = state['job_id']
        cold = RunnerControl(control.root, control.seal)
        with (
            patch.object(app, '_remote_control', return_value=True),
            patch.object(app, '_runner_store', return_value=cold),
            TestClient(app.app) as http,
        ):
            status = http.get(f'/research/{job}')
            self.assertEqual(status.status_code,200)
            downloads = {}
            for entry in status.json()['downloads']:
                binary = http.get(entry['url'])
                self.assertEqual(binary.status_code,200)
                downloads[entry['name']] = binary.content
        self.assertEqual(set(downloads),{BOOK,BUNDLE})
        with ZipFile(BytesIO(downloads[BUNDLE])) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.read(BOOK),downloads[BOOK])
        book = load_workbook(BytesIO(downloads[BOOK]),read_only=True,data_only=True)
        try:
            self.assertEqual(book['Состояние сбора']['A2'].value,'Сбор прерван')
            self.assertEqual(book['Состояние сбора']['B2'].value,SUPPLIER_HOLD_REASON)
            self.assertIn('не подтверждают отсутствие товара',book['Состояние сбора']['C2'].value)
            self.assertEqual(book['Позиции']['C2'].value,'ABC123')
            self.assertEqual(book['Позиции × сайты'].max_row,37)
            held = next(row for row in book['Позиции × сайты'].values if row[3]=='s0.test')
            self.assertEqual(held[5],'Проверка не завершена')
            self.assertIn('защиту от ботов',held[11])
            offers = list(book['Предложения'].values)[1:]
            self.assertFalse(any(row[16]=='Да' for row in offers))
            raw = [(row[6],row[11],row[12],row[16]) for row in offers if type(row[12]) in (int,float)]
            self.assertEqual(raw,[(None,'м',150,'Нет')] if priced else [])
        finally:
            book.close()

    def test_supplier_hold_without_price_delivers_both_reports_and_can_stop(self):
        """A missing quote still yields the original position, coverage and truthful reason."""
        _, control, state = self.exercise()
        self.assertEqual((state['dispatch_state'],state['error_code']),('error',SUPPLIER_HOLD_REPORT))
        self.assertEqual(state['finalization_reason'],SUPPLIER_HOLD_REPORT)
        self.assertTrue(state['partial'])
        self.assertFalse(state['business_complete'])
        self.assertFalse(state['awaiting_supplier'])
        row = state['rows'][0]
        self.assertFalse(row['catalogue_acquisition_running'])
        deferred = next(check for check in row['source_checks'] if check['host']=='s0.test')
        self.assertIsNotNone(deferred.get('deferred_check'))
        self.assertNotEqual(deferred['status'],'no_match')
        self.assertEqual(control.power_demand()['stop_blockers'],0)
        self.check_books(control,state,priced=False)
        with control.lifecycle_fence('fixture-vm','stop','test-stop') as ticket:
            ticket.publish_intent('test-stop-intent')
            control.reconcile_lifecycle(ticket,'stopped')
        self.assertEqual(control.power_demand()['lifecycle']['phase'],'STOPPED')

    def test_supplier_hold_keeps_raw_price_for_review(self):
        """Keep a genuine saved source price without giving it estimate-use authority."""
        _, control, state = self.exercise(priced=True)
        self.check_books(control,state,priced=True)

    def test_no_paid_replay_or_report_authority_on_uncertain_proof_or_cancel(self):
        """Missing or mixed supplier proof and all injected CONTROL races fail closed."""
        cases = ('missing-hold-proof','mixed-hold','provider-hold','cleanup-unconfirmed',
                 'lease-lost','cancel-before-report','late-cancel','changed-checkpoint','half-manifest')
        for fault in cases:
            with self.subTest(fault=fault):
                native, _, state = self.exercise(fault=fault)
                self.assertEqual(state['downloads'],[])
                if fault in {'missing-hold-proof','mixed-hold','provider-hold'}:
                    self.assertEqual(native['status'],'running')
                    self.assertNotIn('supplier_hold_stop',native)
                if fault=='cleanup-unconfirmed':
                    self.assertEqual(native['error_code'],'catalogue_store_error')
                    self.assertNotIn('supplier_hold_stop',native)

    def test_collection_deadline_remains_the_interruption_reason(self):
        """A simultaneous collection reserve uses the pre-existing timer finalization."""
        native, _, state = self.exercise(fault='reserve')
        self.assertNotIn('supplier_hold_stop',native)
        self.assertEqual(state['finalization_reason'],'research_time_reserved')
        self.assertEqual({entry['name'] for entry in state['downloads']},{BOOK,BUNDLE})


if __name__ == '__main__':
    unittest.main()
