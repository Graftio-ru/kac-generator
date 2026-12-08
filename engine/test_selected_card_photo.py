"""Exercise the selected-card command through native CONTROL, RUNNER and cold export."""

import asyncio
import hashlib
import json
import time
from uuid import uuid4
from contextlib import contextmanager, ExitStack
from io import BytesIO
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch
from zipfile import ZipFile

from httpx import ASGITransport, AsyncClient
from openpyxl import load_workbook
from PIL import Image

from engine import app, server_auth, supplier_methods
from engine.runner_control import RunnerControl
from engine.runner_executor import DirectControl, NativeResearchRunner
from engine.search import agent, http_card, whitelist
from engine.search.card_batch import CardSnapshot
from engine.search.catalogue import identity_for_position
from engine.search.product_identity import rendered_identity
from engine.search.session import PersistentSupplierHealth, transport_started
from engine.search.supplier_health_store import Outcome, SupplierHealthStore
from engine import test_native_photo_checkpoint, test_selected_catalogue_proofs

KEY = 'selected-card-photo-fixture-01'
SEAL = 'a' * 64


class PointControl(DirectControl):
    """Observe actual durable ACKs and optionally interrupt one exact stage."""

    def __init__(self, control, stop_at=None):
        """Keep the CONTROL transaction real and add a single synthetic fault."""
        super().__init__(control)
        self.receipts = []
        self.stop_at = stop_at

    def action(self, job, action, token, fence, **fields):
        """Verify cold checkpoint identity and simulate a lost ACK or cancellation."""
        if action == 'checkpoint':
            receipt = fields['public_snapshot']['rows'][0]['selected_card_photo']
            if self.stop_at == 'cancel' and receipt['reason_code'] == 'transport_outcome_unknown':
                self.control.cancel(job)
        result = super().action(job, action, token, fence, **fields)
        if action == 'checkpoint':
            cold = RunnerControl(self.control.root, SEAL).public(job)
            self.receipts.append(cold['rows'][0]['selected_card_photo'])
            if self.stop_at == 'lost_ack' and receipt['reason_code'] == 'transport_outcome_unknown':
                raise TimeoutError('synthetic acknowledged delivery loss')
            if self.stop_at == 'lost_photo_check_ack' and receipt['reason_code'] == 'selected_card_photo_unconfirmed':
                raise TimeoutError('synthetic terminal checkpoint acknowledgement loss')
        return result


class SelectedCardPhotoTests(TestCase):
    """Exercise the actual ASGI route and the native queued envelope."""

    def test_exact_card_request_has_a_control_entry(self):
        """The explicit endpoint validates a closed request before enqueuing any work."""
        response = self.http('POST', '/research/cards/selected-photo', {})
        self.assertEqual(response.status_code, 422)

    def test_explicit_new_photo_has_its_own_control_entry(self):
        """Only the separate explicit action accepts its closed request shape."""
        response = self.http('POST', '/research/cards/selected-photo/new', {})
        self.assertEqual(response.status_code, 422)

    def http(self, method, path, body=None):
        """Call the installed app using in-process ASGI and no socket."""
        async def submit():
            """Invoke the exact CONTROL route with a stable human idempotency key."""
            async with AsyncClient(transport=ASGITransport(app=app.app), base_url='http://control.test') as client:
                return await client.request(method, path, json=body, headers={'Idempotency-Key': KEY})
        return asyncio.run(submit())

    def prepare(self, *, kind=None, stop_at=None, pending=False, missing_article=False, native_article=False):
        """Set up ephemeral native source, health and dispatch stores under the audit guard."""
        stack = self.enterContext(ExitStack())
        seeds = test_selected_catalogue_proofs.SelectedProofTests()
        seeds.setUp()
        self.addCleanup(seeds.doCleanups)
        suppliers = seeds.root / 'suppliers.md'
        suppliers.write_text(
            '| ООО Проверочный продавец | | 7707083893 | https://s0.test |\n'
            '| ООО Второй проверочный продавец | | 7842224734 | https://s1.test |\n'
            '| ООО Третий проверочный продавец | | 7708503727 | https://s2.test |\n'
        )
        stack.enter_context(patch.object(whitelist, 'SUPPLIERS_FILE', suppliers))
        for name in ('_BY_HOST', '_ACTIVE_HOSTS', '_ACTIVE_SOURCE_SHA', '_PRIMARY_REFERENCE_REVISION'):
            stack.enter_context(patch.object(whitelist, name, getattr(whitelist, name)))
        if native_article:
            self.assertTrue(seeds.store.finish_acquisition(seeds.admission))
            seeds.p = seeds.p.model_copy(update={
                'number': 23, 'qty': 14, 'name': 'Лоток перфорированный', 'type_mark': '3526210',
                'source_evidence': {'reader': 'native_pdf', 'cells': {
                    'name': 'Лоток перфорированный', 'article': '3526210', 'maker': 'DKC'}},
            })
            seeds.identity = identity_for_position(seeds.p)
            self.assertEqual(seeds.identity.kind, 'article')
            seeds.admission = seeds.store.acquire_unknown(seeds.identity, seeds.hosts, owner='fixture')
        def seller(url, stamp):
            """Freeze the synthetic approved seller entry for the same seeded observation."""
            from engine.requisites.supplier import captured_seller_evidence, seller_evidence_requisites

            reference = whitelist.capture_seller_reference(url, stamp)
            evidence = captured_seller_evidence(dict(url=url, captured_at=stamp, seller_reference_snapshot=reference))
            requisites = seller_evidence_requisites(evidence)
            self.assertTrue(requisites.inn)
            return requisites.name, requisites.inn, evidence

        saved_code = '' if missing_article or kind == 'missing_legacy_article' else None
        seller_fixture = seller if native_article else None
        source = seeds.source(0, 130, manufacturer_code=saved_code, seller=seller_fixture)
        other = seeds.source(1, 200, photo=True, seller=seller_fixture)
        if native_article:
            seeds.source(2, 220, photo=True, seller=seller_fixture)
        if kind == 'pending' or pending:
            seeds.store.card_operation(seeds.identity.key, 's0.test', source.url,
                                       operation_id='b' * 32, acquisition=seeds.admission)
        self.assertTrue(seeds.store.finish_acquisition(seeds.admission))
        revision = seeds.store.read_snapshot([seeds.identity])['revision']
        payload = dict(position=seeds.p.model_dump(mode='json'), url=source.url, product_id=seeds.identity.key,
                       observation_id=source.observation_id, expected_revision=revision)
        if kind == 'stale':
            payload['expected_revision'] -= 1
        if kind == 'foreign':
            payload['url'] = other.url
        root = seeds.root
        control = RunnerControl(root / 'control', SEAL, lease_seconds=1800)
        observer = PointControl(control, stop_at)
        test_native_photo_checkpoint.NativePhotoCheckpointTests.set_power(control, 'start', 'running')
        stack.enter_context(patch.object(app, '_remote_control', return_value=True))
        stack.enter_context(patch.object(app, '_runner_store', return_value=control))
        stack.enter_context(patch.object(app, '_catalogue_store', return_value=seeds.store))
        stack.enter_context(patch.object(server_auth, 'approval_actor', return_value='server-basic:fixture'))
        stack.enter_context(patch.object(app, 'RESEARCH_JOB_DIR', root / 'native'))
        stack.enter_context(patch.object(app, 'CACHE_DIR', root))
        stack.enter_context(patch.object(agent, 'CACHE_DIR', root))
        stack.enter_context(patch.object(http_card, 'CACHE_DIR', root))
        self.assertIsNotNone(whitelist.seller_reference_for(source.url))
        stack.enter_context(patch('engine.builders.research_package.CACHE_DIR', root))
        stack.enter_context(patch('engine.search.whitelist.whitelist_hosts', return_value=seeds.hosts))
        stack.enter_context(patch.object(supplier_methods, 'selected',
                                         return_value=dict(host='s0.test', method='browser', revision=1)))
        self.health_now = time.time()
        def supplier_clock():
            """Advance the disposable admission journal without waiting in real time."""
            return self.health_now

        what = SupplierHealthStore(root / 'supplier_health.sqlite3', cooldown_seconds=60, clock=supplier_clock)
        if kind == 'cooldown':
            admission = what.acquire('s0.test')
            self.assertTrue(what.finish(admission, Outcome.NETWORK_TIMEOUT))
        def fixture_health(hosts):
            """Use the configured supplier admission logic with a disposable health journal."""
            return PersistentSupplierHealth(what, hosts)

        stack.enter_context(patch('engine.selected_card_photo.PersistentSupplierHealth', side_effect=fixture_health))
        stack.enter_context(patch('engine.search.card_batch.extract_batch', side_effect=AssertionError('model forbidden')))
        stack.enter_context(patch('engine.llm.complete_json', side_effect=AssertionError('model forbidden')))
        self.browser = stack.enter_context(patch.object(app, '_browser_factory'))
        self.render = stack.enter_context(patch.object(agent, '_capture_rendered_card',
                                                        side_effect=AssertionError('unexpected supplier I/O')))
        return seeds, source, control, observer, payload

    def explicit_request(self, payload, *parents):
        """Form the same closed request an authorized human sends to the separate endpoint."""
        return dict(payload, parent_pending_ids=list(parents or ('b' * 32,)),
                    reason='Exact new same-card price and photograph')

    def enqueue_explicit(self, payload):
        """Read the actual CONTROL response, including the fixed unspent grant and child."""
        response = self.http('POST', '/research/cards/selected-photo/new', payload)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(set(result), {'job_id','grant_id','operation_id'})
        self.assertNotEqual(result['operation_id'], 'b' * 32)
        return result

    def enqueue(self, payload):
        """Verify exact duplicate idempotency and conflicting input at normal CONTROL."""
        response = self.http('POST', '/research/cards/selected-photo', payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.http('POST', '/research/cards/selected-photo', payload).json(), response.json())
        changed = {**payload, 'expected_revision': payload['expected_revision'] + 1}
        self.assertEqual(self.http('POST', '/research/cards/selected-photo', changed).status_code, 409)
        return response.json()['job_id']

    def execute(self, seeds, control, observer, job):
        """Run the actual winning claim and clean up its in-process native store."""
        claim = control.claim('fixture-runner', SEAL)
        self.assertEqual(claim['job_id'], job)
        runner = NativeResearchRunner(seeds.root / 'runner', observer, app, heartbeat_seconds=1000)
        try:
            return runner.execute(claim, SEAL)
        finally:
            app._research_store().close()
            app.RESEARCH_JOBS.pop(job, None)
            app._RESEARCH_INPUTS.pop(job, None)

    def exports(self, control, job):
        """Stop the disposable RUNNER lifecycle and read only the cold CONTROL HTTP artifacts."""
        test_native_photo_checkpoint.NativePhotoCheckpointTests.set_power(control, 'stop', 'stopped')
        cold = RunnerControl(control.root, SEAL)
        with (patch.object(app, '_catalogue_store', side_effect=AssertionError('cold catalogue access')),
              patch.object(app, '_runner_store', return_value=cold)):
            response = self.http('GET', f'/research/{job}')
            self.assertEqual(response.status_code, 200)
            public = response.json()
            files = {}
            for item in public['downloads']:
                response = self.http('GET', item['url'])
                self.assertEqual(response.status_code, 200)
                self.assertEqual(hashlib.sha256(response.content).hexdigest(), item['sha256'])
                files[item['name']] = response.content
        return public, files

    def assert_export_reason(self, files, job, receipt):
        """Check exact durable job/operation status in standalone and packaged native XLSX."""
        with ZipFile(BytesIO(files['supplier-research-package.zip'])) as archive:
            packed_workbook = archive.read('supplier-research-summary.xlsx')
        for raw in (files['supplier-research-summary.xlsx'], packed_workbook):
            book = load_workbook(BytesIO(raw))
            try:
                content = ' '.join(str(cell.value) for row in book['Позиции'] for cell in row if cell.value)
                self.assertIn(receipt['reason_code'], content)
                self.assertIn(job, content)
                self.assertIn(receipt['operation_id'] or 'не выделена', content)
                if 'photo_check' in receipt:
                    self.assertIn(receipt['photo_check']['stage'], content)
                    self.assertIn(receipt['photo_check']['code'], content)
            finally:
                book.close()

    def refusal(self, kind, expected, *, stop_at=None):
        """Run a no-send case end to end and verify there is no leaked quote."""
        seeds, source, control, observer, payload = self.prepare(kind=kind, stop_at=stop_at)
        job = self.enqueue(payload)
        ack = self.execute(seeds, control, observer, job)
        public, files = self.exports(control, job)
        self.assertEqual(ack['state'], 'cancelled' if stop_at == 'cancel' else 'done')
        self.assertIs(public['partial'], True)
        self.assertIs(public['business_complete'], False)
        row, = public['rows']
        receipt = row['selected_card_photo']
        self.assertEqual(receipt['reason_code'], expected, receipt)
        self.assertIs(receipt['request_sent'], False)
        self.assertEqual(row['offers'], [])
        self.assertEqual(row['candidates'], [])
        self.assertEqual(receipt, observer.receipts[-1])
        self.assert_export_reason(files, job, receipt)
        self.browser.assert_not_called()
        self.render.assert_not_called()
        return receipt

    def test_stale_selection_refuses_without_reservation(self):
        """A changed catalogue revision must fail before any operation ID is reserved."""
        self.assertIsNone(self.refusal('stale', 'selected_card_stale')['operation_id'])

    def test_foreign_head_refuses_without_reservation(self):
        """A valid observation ID cannot authorize a different canonical card URL."""
        self.assertIsNone(self.refusal('foreign', 'selected_card_stale')['operation_id'])

    def test_pending_refuses_without_reservation(self):
        """An unknown earlier operation stays pending and receives no replay authority."""
        self.assertIsNone(self.refusal('pending', 'card_pending_unknown')['operation_id'])

    def assert_explicit_workbooks(self, files, grant, *, price=None):
        """Require the spent grant and child on both native workbook variants."""
        with ZipFile(BytesIO(files['supplier-research-package.zip'])) as archive:
            packaged = archive.read('supplier-research-summary.xlsx')
        for raw in (files['supplier-research-summary.xlsx'], packaged):
            book = load_workbook(BytesIO(raw))
            try:
                context = ' '.join(str(cell.value) for row in book['Позиции'] for cell in row if cell.value)
                for key in ('grant_id', 'operation_id'):
                    self.assertIn(grant[key], context)
                if price is not None:
                    self.assertTrue(any(cell.value == price for sheet in book for row in sheet for cell in row))
            finally:
                book.close()

    def test_explicit_child_once_after_lost_submit_ack_reaches_cold_reports(self):
        """Commit the human intent once, recover its ACK, and deliver only the new child proof."""
        from engine.runner_protocol import digest
        from engine.search import known_capture_intent

        seeds, source, control, observer, payload = self.prepare(pending=True)
        parent = self.last_journal_operation(seeds, 'b' * 32)
        body = self.explicit_request(payload)
        self.assertEqual(self.http('POST', '/research/cards/selected-photo', body).status_code, 422)
        first = control.enqueue_explicit_point_photo

        def lose_submit_ack(*args, **kwargs):
            """Drop only the first HTTP handler response after its real dispatch transaction."""
            first(*args, **kwargs)
            raise TimeoutError('synthetic submit ACK lost')

        with patch.object(known_capture_intent, 'issue_point_authority', wraps=known_capture_intent.issue_point_authority) as mint:
            with patch.object(control, 'enqueue_explicit_point_photo', side_effect=lose_submit_ack):
                with self.assertRaises(TimeoutError):
                    self.enqueue_explicit(body)
            approved = self.enqueue_explicit(body)
            self.assertEqual(self.enqueue_explicit(body), approved)
            changed = dict(body, reason='Changed authority input')
            self.assertEqual(self.http('POST', '/research/cards/selected-photo/new', changed).status_code, 409)
            with patch.object(server_auth, 'approval_actor', return_value='server-basic:another'):
                self.assertEqual(self.http('POST', '/research/cards/selected-photo/new', body).status_code, 409)
            mint.assert_called_once()

        self.use_render_fixture(seeds, source)
        job = approved['job_id']
        self.execute(seeds, control, observer, job)
        public, files = self.exports(control, job)
        row, = public['rows']
        receipt = row['selected_card_photo']
        self.assertEqual(receipt['reason_code'], 'selected_card_observed')
        self.assertEqual(receipt['operation_id'], approved['operation_id'])
        self.assertEqual(receipt['observation']['amount'], 145)
        self.assertEqual(receipt['observation']['sale_unit'], 'шт')
        self.assertNotIn('photo_check', receipt)
        self.assertEqual(receipt['explicit_authority'], dict(
            grant_id=approved['grant_id'], operation_id=approved['operation_id'],
            parent_count=1, parent_pending_sha256=digest(['b' * 32]),
        ))
        self.assertEqual(self.last_journal_operation(seeds, 'b' * 32), parent)
        self.assertEqual(self.last_journal_operation(seeds, approved['operation_id'])['state'], 'resolved')
        attempts = seeds.store.lookup(seeds.identity)['refresh_attempts']
        linked, = [attempt['card_operation'] for attempt in attempts
                  if attempt.get('card_operation', {}).get('operation_id') == approved['operation_id']
                  and 'captured_input' in attempt['card_operation']['evidence']]
        self.assertEqual(linked['evidence']['captured_input']['url'], source.url)
        self.assertEqual(linked['evidence']['explicit_new_intent']['parent_pending_ids'], ['b' * 32])
        self.assertEqual([offer['url'] for offer in row['offers']], [source.url])
        self.assertEqual(hashlib.sha256(files[f"selected-card-{approved['operation_id']}.png"]).hexdigest(),
                         receipt['observation']['image_sha256'])
        with ZipFile(BytesIO(files['supplier-research-package.zip'])) as archive:
            photos = [info for info in archive.infolist() if info.filename.endswith('.png')]
            self.assertTrue(photos)
            self.assertEqual({hashlib.sha256(archive.read(info)).hexdigest() for info in photos},
                             {receipt['observation']['image_sha256']})
        self.assert_export_reason(files, job, receipt)
        self.assert_explicit_workbooks(files, approved, price=145)
        self.render.assert_called_once()
        self.assertEqual(self.render.call_args.args[1], source.url)
        self.browser.assert_called_once()

    def assert_explicit_refusal(self, seeds, control, observer, approved, reason, *, reserve=False):
        """Check definitive no-send in the exact books and stable native reservation boundary."""
        parent = self.last_journal_operation(seeds, 'b' * 32)
        job = approved['job_id']
        self.execute(seeds, control, observer, job)
        public, files = self.exports(control, job)
        receipt = public['rows'][0]['selected_card_photo']
        self.assertEqual(receipt['reason_code'], reason, receipt)
        self.assertIs(receipt['request_sent'], False)
        self.assertEqual(receipt['operation_id'], approved['operation_id'] if reserve else None)
        self.assertEqual(self.last_journal_operation(seeds, 'b' * 32), parent)
        self.browser.assert_not_called()
        self.render.assert_not_called()
        self.assert_export_reason(files, job, receipt)
        self.assert_explicit_workbooks(files, approved)
        marker = self.explicit_spend_file(seeds, approved)
        self.assertEqual(marker.is_file(), reserve)
        if reserve:
            child = self.last_journal_operation(seeds, approved['operation_id'])
            self.assertEqual(child['state'], 'resolved')
            self.assertEqual(child['evidence']['basis'], 'selected_card_proven_presend')
            self.assertEqual(child['evidence']['reason_code'], reason)
            self.assertEqual(child['evidence']['explicit_new_intent']['grant_id'], approved['grant_id'])

    def explicit_spend_file(self, seeds, approved):
        """Locate the exercised owned-capture ledger inside the disposable test root."""
        return seeds.root.parent / 'known_capture_spends' / (approved['grant_id'] + '-' +
                                                             approved['operation_id'] + '.spent')

    def test_expired_explicit_child_readback_is_stable_and_never_spent(self):
        """Same-key retry after expiry returns the original job, while claim cannot start capture."""
        seeds, _source, control, observer, payload = self.prepare(pending=True)
        body = self.explicit_request(payload)

        def past():
            """Issue the real immutable grant below the present execution clock."""
            return time.time() - 1801

        with patch.object(control, 'clock', past):
            approved = self.enqueue_explicit(body)
        self.assertEqual(self.enqueue_explicit(body), approved)
        self.assert_explicit_refusal(seeds, control, observer, approved, 'selected_card_authority_expired')

    def test_expiry_after_reservation_ack_cannot_open_browser(self):
        """A grant expiring while CONTROL acknowledges reservation cannot reach the browser factory."""
        from types import SimpleNamespace
        from engine.search import known_capture_intent

        seeds, _source, control, observer, payload = self.prepare(pending=True)
        approved = self.enqueue_explicit(self.explicit_request(payload))
        action = observer.action
        advance = 0

        def wall_clock():
            """Move only the grant clock, preserving native lease and supplier clocks."""
            return time.time() + advance

        def expire_after_ack(job, name, token, fence, **fields):
            """Let the real checkpoint commit before expiring this explicit grant."""
            nonlocal advance
            result = action(job, name, token, fence, **fields)
            if name == 'checkpoint' and observer.receipts[-1]['reason_code'] == 'transport_outcome_unknown':
                advance = 1801
            return result

        with (patch.object(known_capture_intent, 'time', SimpleNamespace(time=wall_clock)),
              patch.object(observer, 'action', side_effect=expire_after_ack)):
            self.execute(seeds, control, observer, approved['job_id'])
        public, files = self.exports(control, approved['job_id'])
        receipt = public['rows'][0]['selected_card_photo']
        self.assertEqual(receipt['reason_code'], 'selected_card_authority_expired')
        self.assertEqual(receipt['operation_id'], approved['operation_id'])
        self.assertIs(receipt['request_sent'], False)
        self.assert_explicit_workbooks(files, approved)
        self.assertEqual(self.last_journal_operation(seeds, 'b' * 32)['state'], 'pending')
        self.assertEqual(self.last_journal_operation(seeds, approved['operation_id'])['state'], 'pending')
        self.browser.assert_not_called()
        self.render.assert_not_called()

    def test_explicit_wrong_pending_set_cannot_spend(self):
        """A different parent set fails admission even when the approved selection is current."""
        seeds, _source, control, observer, payload = self.prepare(pending=True)
        approved = self.enqueue_explicit(self.explicit_request(payload, 'c' * 32))
        self.assert_explicit_refusal(seeds, control, observer, approved, 'selected_card_pending_changed')

    def test_explicit_journal_budget_refuses_before_spend(self):
        """A child whose linked evidence would exceed the native journal bound never consumes authority."""
        seeds, _source, control, observer, payload = self.prepare(pending=True)
        parents = [f'{index:032x}' for index in range(260)]
        approved = self.enqueue_explicit(self.explicit_request(payload, *parents))
        self.assert_explicit_refusal(seeds, control, observer, approved, 'selected_card_authority_refused')

    def test_explicit_revision_change_between_allocation_and_spend(self):
        """A native writer on another URL after allocation advances the revision and prevents spending."""
        seeds, _source, control, observer, payload = self.prepare(pending=True)
        approved = self.enqueue_explicit(self.explicit_request(payload))
        allocate = seeds.store.acquire_missing
        unrelated_url = next(url for url in seeds.sources if 's1.test' in url)

        def intervene(*args, **kwargs):
            """Advance the actual catalogue revision without changing the selected head or parents."""
            admission = allocate(*args, **kwargs)
            seeds.store.record_refresh_attempt(seeds.identity.key,'s1.test',unrelated_url,
                attempted_at=time.time(),outcome='unknown',reason='fixture competing writer')
            return admission

        with patch.object(seeds.store, 'acquire_missing', side_effect=intervene):
            self.assert_explicit_refusal(seeds, control, observer, approved, 'selected_card_stale')

    def test_explicit_wrong_starting_head_cannot_spend(self):
        """A current catalogue revision by itself gives no permission to change the selected head."""
        seeds, _source, control, observer, payload = self.prepare(pending=True)
        body = self.explicit_request(dict(payload, observation_id='d' * 32))
        approved = self.enqueue_explicit(body)
        self.assert_explicit_refusal(seeds, control, observer, approved, 'selected_card_stale')

    def test_explicit_cancellation_under_reservation_writer_never_spends(self):
        """A CONTROL cancel visible only after acquiring the native writer prevents the durable spend."""
        seeds, _source, control, observer, payload = self.prepare(pending=True)
        approved = self.enqueue_explicit(self.explicit_request(payload))
        matches = seeds.store._card_head_matches

        def cancel_with_writer(*args):
            """Set real CONTROL cancellation after the exact head check in the native transaction."""
            result = matches(*args)
            control.cancel(approved['job_id'])
            return result

        with patch.object(seeds.store, '_card_head_matches', side_effect=cancel_with_writer):
            self.assert_explicit_refusal(seeds, control, observer, approved, 'selected_card_cancelled')

    def test_explicit_fence_loss_under_spend_writer_never_navigates(self):
        """Loss of the CONTROL lease inside the native writer refuses even a correct head and parents."""
        from engine.selected_card_photo import PointCheckpointFailed

        seeds, _source, control, observer, payload = self.prepare(pending=True)
        body = self.explicit_request(payload)
        approved = self.enqueue_explicit(body)
        matches = seeds.store._card_head_matches

        def expire_with_writer(*args):
            """Expire the real dispatch lease before its after-lock heartbeat."""
            result = matches(*args)
            with control.tx() as database:
                database.execute('UPDATE dispatch SET lease=0 WHERE id=?', (approved['job_id'],))
            return result

        with (patch.object(seeds.store, '_card_head_matches', side_effect=expire_with_writer),
              self.assertRaises(PointCheckpointFailed)):
            self.execute(seeds, control, observer, approved['job_id'])
        self.assertFalse(self.explicit_spend_file(seeds, approved).exists())
        self.assertEqual(self.last_journal_operation(seeds, 'b' * 32)['state'], 'pending')
        self.assertEqual(self.enqueue_explicit(body), approved)
        self.assertIsNone(control.claim('fixture-runner', SEAL))
        self.browser.assert_not_called()
        self.render.assert_not_called()

    def test_native_rollback_does_not_refund_spent_explicit_permission(self):
        """A failed SQLite reservation after file fsync preserves the one-use marker and no wire."""
        import sqlite3

        seeds, _source, control, observer, payload = self.prepare(pending=True)
        body = self.explicit_request(payload)
        approved = self.enqueue_explicit(body)
        marker = self.explicit_spend_file(seeds, approved)
        bump = seeds.store._revision
        fault_observed = False

        def fail_native_reservation(database):
            """Roll back the exact native transaction after durable authority consumption."""
            nonlocal fault_observed
            revision = bump(database)
            if marker.is_file() and not fault_observed:
                fault_observed = True
                raise sqlite3.OperationalError('synthetic reservation rollback')
            return revision

        with patch.object(seeds.store, '_revision', side_effect=fail_native_reservation):
            self.execute(seeds, control, observer, approved['job_id'])
        self.assertTrue(fault_observed and marker.is_file())
        self.assertEqual(json.loads(marker.read_text())['new_operation_id'], approved['operation_id'])
        self.assertEqual(self.last_journal_operation(seeds, 'b' * 32)['state'], 'pending')
        self.assertFalse(any(value.get('card_operation', {}).get('operation_id') == approved['operation_id']
                             for value in seeds.store.lookup(seeds.identity)['refresh_attempts']))
        self.assertEqual(self.enqueue_explicit(body), approved)
        self.assertIsNone(control.claim('fixture-runner', SEAL))
        public, files = self.exports(control, approved['job_id'])
        receipt = public['rows'][0]['selected_card_photo']
        self.assertEqual(receipt['reason_code'], 'selected_card_processing_failed')
        self.assertIsNone(receipt['operation_id'])
        self.assertIs(receipt['request_sent'], False)
        self.assert_explicit_workbooks(files, approved)
        self.browser.assert_not_called()
        self.render.assert_not_called()

    def test_explicit_cooldown_resolves_only_the_new_presend_child(self):
        """Typed deferral settles only the exact allocated child and keeps the prior uncertainty."""
        seeds, _source, control, observer, payload = self.prepare(kind='cooldown', pending=True)
        approved = self.enqueue_explicit(self.explicit_request(payload))
        self.assert_explicit_refusal(seeds, control, observer, approved, 'supplier_cooldown', reserve=True)

    def test_confirmed_explicit_cancellation_resolves_only_the_new_child(self):
        """The explicit reservation may close itself after same-fence cancellation before navigation."""
        seeds, _source, control, observer, payload = self.prepare(stop_at='cancel', pending=True)
        approved = self.enqueue_explicit(self.explicit_request(payload))
        self.assert_explicit_refusal(seeds, control, observer, approved, 'selected_card_cancelled', reserve=True)

    def test_explicit_lost_reservation_checkpoint_preserves_spend_and_parent(self):
        """A committed but unacknowledged checkpoint permits cold recovery and never a second wire."""
        from engine.selected_card_photo import PointCheckpointFailed

        seeds, _source, control, observer, payload = self.prepare(stop_at='lost_ack', pending=True)
        parent = self.last_journal_operation(seeds, 'b' * 32)
        body = self.explicit_request(payload)
        approved = self.enqueue_explicit(body)
        with self.assertRaises(PointCheckpointFailed):
            self.execute(seeds, control, observer, approved['job_id'])
        self.assertEqual(self.enqueue_explicit(body), approved)
        self.browser.assert_not_called()
        self.render.assert_not_called()
        self.assertTrue(self.explicit_spend_file(seeds, approved).is_file())
        self.assertEqual(self.last_journal_operation(seeds, 'b' * 32), parent)
        self.assertEqual(self.last_journal_operation(seeds, approved['operation_id'])['state'], 'pending')
        with control.tx() as database:
            database.execute('UPDATE dispatch SET lease=0 WHERE id=?', (approved['job_id'],))
        self.assert_recovered_unknown(control, approved['job_id'])
        self.assertIsNone(control.claim('fixture-runner', SEAL))

    def test_cooldown_durable_without_browser(self):
        """The actual admission deferral carries exact no-send and prior transport evidence."""
        receipt = self.refusal('cooldown', 'supplier_cooldown')
        self.assertIsNotNone(receipt['operation_id'])
        self.assertEqual(receipt['supplier_check']['failure_code'], 'network_timeout')
        self.assertGreater(receipt['supplier_check']['retry_at'], receipt['supplier_check']['deferred_at'])

    def test_cancellation_after_reservation_closes_without_supplier(self):
        """A fresh same-fence cancellation is persisted with the allocated ID and cold exports."""
        self.assertIsNotNone(self.refusal(None, 'selected_card_cancelled', stop_at='cancel')['operation_id'])

    def point_cdp_failure(self, page, passive, cdp, url, boundary):
        """Generate exact or deliberately unbound SDK and CDP events without a socket."""
        from playwright.sync_api import Error as PlaywrightError, TimeoutError as NavigationTimeout

        network_id = 'fixture-document'
        frame = 'fixture-main'
        redirect = boundary in {'redirect_guard', 'redirect_unacknowledged'}
        altered_sdk_codes = {'bare_aborted':'ERR_ABORTED', 'mismatched_sdk':'ERR_CONNECTION_RESET'}
        sdk_code = 'ERR_BLOCKED_BY_CLIENT' if redirect else altered_sdk_codes.get(boundary, 'ERR_NAME_NOT_RESOLVED')
        cdp.session.send = AsyncMock(return_value={})
        if boundary == 'redirect_unacknowledged':
            async def fail_ack(method, _fields):
                """Leave the guard command result unproved even if CDP later signals a failure."""
                if method == 'Fetch.failRequest':
                    raise PlaywrightError('fixture private browser message')
                return {}
            cdp.session.send.side_effect = fail_ack

        def emit(event, data):
            """Send each event only to its real registered passive Network callback."""
            callbacks = dict(entry.args for entry in passive.on.call_args_list)
            callbacks[event](data)

        def goto(*_args, **_kwargs):
            """Complete one admitted document request, with an optional guarded redirect."""
            paused = cdp.session.on.call_args.args[1]
            doc = dict(requestId=network_id, frameId=frame, loaderId=network_id, type='Document',
                       request=dict(url=url, method='GET'))
            emit('Network.requestWillBeSent', doc)
            asyncio.run(paused(dict(requestId='fixture-fetch', networkId=network_id, frameId=frame,
                                    resourceType='Document', request=doc['request'])))
            if boundary in {'explicit_http', 'explicit_disk_cache'}:
                # The accepted request and same-ID stack status are identical in both cases.
                emit('Network.responseReceivedExtraInfo', dict(requestId=network_id, statusCode=403))
                response = dict(url=url, status=403, connectionReused=False, protocol='h2',
                                remoteIPAddress='192.0.2.1', fromDiskCache=boundary == 'explicit_disk_cache')
                emit('Network.responseReceived', dict(requestId=network_id, type='Document',
                     frameId=frame, loaderId=network_id, response=response, hasExtraInfo=True))
                raise NavigationTimeout('fixture private browser message')
            failed = dict(requestId=network_id, type='Document', canceled=False,
                          errorText='net::ERR_NAME_NOT_RESOLVED')
            if redirect:
                target = dict(url=url + '/neighbor', method='GET')
                emit('Network.requestWillBeSent', dict(doc, request=target, redirectResponse={'status':302}))
                asyncio.run(paused(dict(requestId='fixture-redirect', networkId=network_id, frameId=frame,
                    resourceType='Document', redirectedRequestId='fixture-fetch', request=target)))
                failed.update(errorText='net::ERR_BLOCKED_BY_CLIENT', blockedReason='inspector')
            if boundary == 'bare_aborted':
                failed.update(errorText='net::ERR_ABORTED', canceled=True)
            if boundary == 'wrong_frame':
                failed['frameId'] = 'another-frame'
            if boundary in {'ambiguous_event', 'competing_timeout'}:
                emit('Network.loadingFailed', dict(failed, requestId='unseen'))
            if boundary == 'cleanup_only':
                def close(**_kwargs):
                    """Generate a late exact-looking CDP event only after the goto has failed."""
                    emit('Network.loadingFailed', failed)
                page.close.side_effect = close
            elif boundary != 'clean_timeout':
                emit('Network.loadingFailed', failed)
            if boundary in {'clean_timeout', 'competing_timeout'}:
                raise NavigationTimeout('fixture private browser message')
            raise PlaywrightError(f'Page.goto: net::{sdk_code} at fixture private browser message')

        page.goto.side_effect = goto

    def browser_failure(self, boundary, *, explicit=False):
        """Run Browser.page through the real dispatcher with a controlled browser SDK boundary."""
        from playwright.sync_api import Error as PlaywrightError
        from engine.browser import Browser

        seeds, source, control, observer, payload = self.prepare(pending=explicit)
        context = MagicMock()
        page = context.new_page.return_value
        page.context = context
        page.url = source.url
        cdp = MagicMock()
        cdp.send.return_value = {'frameTree': {'frame': {'id': 'fixture-main'}}}
        failure = PlaywrightError('fixture private browser message')
        stack = self.enterContext(ExitStack())
        if boundary == 'guard':
            context.route.side_effect = failure
        elif boundary == 'goto':
            page.goto.side_effect = failure
        elif boundary == 'timeout':
            from playwright.sync_api import TimeoutError as NavigationTimeout
            page.goto.side_effect = NavigationTimeout('fixture private browser message')
        elif boundary in {'network', 'wrong_frame', 'mismatched_sdk', 'ambiguous_event', 'cleanup_only',
                          'bare_aborted', 'redirect_guard', 'redirect_unacknowledged',
                          'clean_timeout', 'competing_timeout', 'explicit_http', 'explicit_disk_cache'}:
            self.point_cdp_failure(page, context.new_cdp_session.return_value, cdp, source.url, boundary)
        else:
            response = page.goto.return_value
            response.url = source.url
            response.status = 200
            def verify(_self, _actual):
                """This fixture completes page validation before a separate adapter failure."""
                return None

            if boundary == 'response':
                stack.enter_context(patch('engine.browser.SelectedDocument.verify', new=verify))
                stack.enter_context(patch.object(supplier_methods, 'response', side_effect=failure))

        def render(browser, url, *_args, **_kwargs):
            """Use the production page gate and never synthesize an observation after failure."""
            with browser.page(url):
                self.fail('fixture failure did not interrupt browser page')

        self.browser.side_effect = Browser
        self.render.side_effect = render
        stack.enter_context(patch.object(Browser, '_context_for_url', return_value=context))
        context.new_cdp_session.return_value.send.return_value = cdp.send.return_value
        stack.enter_context(patch('engine.bounded_cdp.page_cdp', return_value=cdp))
        if explicit:
            parent = self.last_journal_operation(seeds, 'b' * 32)
            approved = self.enqueue_explicit(self.explicit_request(payload))
            job = approved['job_id']
        else:
            job = self.enqueue(payload)
        self.execute(seeds, control, observer, job)
        if explicit:
            self.assertEqual(self.last_journal_operation(seeds, 'b' * 32), parent)
        public, files = self.exports(control, job)
        row, = public['rows']
        receipt = row['selected_card_photo']
        self.assertEqual(receipt, observer.receipts[-1])
        self.assertEqual(receipt['reason_code'], 'selected_card_transport_failed')
        self.assertIsNotNone(receipt['operation_id'])
        if explicit:
            self.assertEqual(receipt['operation_id'], approved['operation_id'])
            self.assertEqual(receipt['explicit_authority']['grant_id'], approved['grant_id'])
            self.assert_explicit_workbooks(files, approved)
        self.assertEqual(row['offers'], [])
        self.assertFalse(any(name.endswith('.png') for name in files))
        self.assertEqual(page.goto.call_count, int(boundary != 'guard'))
        self.assertEqual(self.last_journal_operation(seeds, receipt['operation_id'])['state'], 'pending')
        self.assert_export_reason(files, job, receipt)
        return receipt, files, public

    def assert_browser_check_in_exports(self, files, check):
        """Read both ordinary workbooks and require the exact safe diagnostic, without private text."""
        with ZipFile(BytesIO(files['supplier-research-package.zip'])) as archive:
            packaged = archive.read('supplier-research-summary.xlsx')
        for raw in (files['supplier-research-summary.xlsx'], packaged):
            book = load_workbook(BytesIO(raw))
            try:
                context = ' '.join(str(cell.value) for row in book['Позиции'] for cell in row if cell.value)
                self.assertIn(check['stage'], context)
                self.assertIn(check['code'], context)
                self.assertNotIn('fixture private browser message', context)
            finally:
                book.close()

    def test_browser_guard_refusal_retains_proven_no_send(self):
        """The observed CDP setup refusal precedes navigation and reaches both cold reports."""
        receipt, files, _ = self.browser_failure('guard')
        self.assertIs(receipt['request_sent'], False)
        check = {'stage':'browser_guard', 'code':'selected_document_guard_unavailable'}
        self.assertEqual(receipt.get('transport_check'), check)
        self.assert_browser_check_in_exports(files, check)

    def test_browser_goto_failure_keeps_unknown_delivery(self):
        """An actual page.goto error carries its safe stage while supplier delivery stays unknown."""
        receipt, files, _ = self.browser_failure('goto')
        self.assertIsNone(receipt['request_sent'])
        check = {'stage':'browser_navigation', 'code':'selected_document_navigation_failed'}
        self.assertEqual(receipt.get('transport_check'), check)
        self.assert_browser_check_in_exports(files, check)

    def test_selected_sdk_timeout_retains_exact_stage_without_send_claim(self):
        """Freeze only the SDK timeout subtype through the real cold point receipt and reports."""
        receipt, files, _ = self.browser_failure('timeout')
        self.assertIsNone(receipt['request_sent'])
        check = {'stage':'browser_navigation', 'code':'selected_document_navigation_timeout'}
        self.assertEqual(receipt.get('transport_check'), check)
        self.assert_browser_check_in_exports(files, check)

    def test_explicit_timeout_keeps_response_and_delivery_unknown_without_cdp(self):
        """Keep SDK timeout evidence and the child binding without claiming a response or delivery."""
        receipt, files, _ = self.browser_failure('timeout', explicit=True)
        self.assertIsNone(receipt['request_sent'])
        check = dict(stage='browser_navigation', code='selected_document_navigation_timeout',
                     capture='incomplete', first_response='unknown', status=None,
                     initial_admission='unknown', causal_guard='unknown')
        self.assertEqual(receipt.get('transport_check'), check)
        self.assert_browser_check_in_exports(files, check)

    def test_explicit_bound_http_status_reaches_both_cold_workbooks(self):
        """One exact first Document and matching stack event preserve the 403 despite timeout."""
        self.assert_explicit_response_status('explicit_http', 403)

    def test_explicit_cached_http_status_remains_unknown(self):
        """Disk cache vetoes an otherwise identical Document status and stack witness."""
        self.assert_explicit_response_status('explicit_disk_cache', None)

    def assert_explicit_response_status(self, boundary: str, status: int | None):
        """Check the closed cold receipt and workbook rendering without inferring supplier delivery."""
        receipt, files, _ = self.browser_failure(boundary, explicit=True)
        self.assertIsNone(receipt['request_sent'])
        observed = status is not None
        check = dict(stage='browser_navigation', code='selected_document_navigation_timeout',
                     capture='bound' if observed else 'incomplete',
                     first_response='observed' if observed else 'unknown', status=status,
                     initial_admission='acknowledged', causal_guard='unknown')
        self.assertEqual(receipt.get('transport_check'), check)
        with ZipFile(BytesIO(files['supplier-research-package.zip'])) as archive:
            packed = archive.read('supplier-research-summary.xlsx')
        for raw in (files['supplier-research-summary.xlsx'], packed):
            book = load_workbook(BytesIO(raw))
            try:
                context = ' '.join(str(cell.value) for row in book['Позиции'] for cell in row if cell.value)
                self.assertIn('первый ответ: ' + check['first_response'], context)
                self.assertEqual('HTTP 403' in context, observed)
            finally:
                book.close()

    def assert_cold_navigation_code(self, boundary, expected):
        """Bind the exact subtype to the unchanged pending operation and both ordinary workbooks."""
        receipt, files, public = self.browser_failure(boundary)
        self.assertIsNone(receipt['request_sent'])
        check = {'stage':'browser_navigation', 'code':expected}
        self.assertEqual(receipt.get('transport_check'), check)
        self.assert_browser_check_in_exports(files, check)
        self.assertNotIn('fixture-document', json.dumps(public))
        self.assertNotIn('browser_transport_traces', json.dumps(public))

    def test_bound_primary_document_failure_is_typed(self):
        """One exact first Document DNS failure matching the SDK code reaches cold CONTROL."""
        self.assert_cold_navigation_code('network', 'selected_document_network_name_not_resolved')

    def test_acknowledged_primary_redirect_abort_is_typed(self):
        """Correlate the owned main redirect's acknowledged abort and matching inspector failure."""
        self.assert_cold_navigation_code('redirect_guard', 'selected_document_navigation_guard_blocked')

    def test_unacknowledged_redirect_abort_remains_generic(self):
        """A blocked-looking CDP event cannot prove that the local guard acknowledged its abort."""
        self.assert_cold_navigation_code('redirect_unacknowledged', 'selected_document_navigation_failed')

    def test_foreign_frame_failure_remains_generic(self):
        """A Document event from another frame cannot classify the selected primary request."""
        self.assert_cold_navigation_code('wrong_frame', 'selected_document_navigation_failed')

    def test_mismatched_sdk_and_cdp_codes_remain_generic(self):
        """Competing browser observations do not support either subtype."""
        self.assert_cold_navigation_code('mismatched_sdk', 'selected_document_navigation_failed')

    def test_unbound_competing_document_failure_remains_generic(self):
        """A second unbound Document failure prevents exact point attribution."""
        self.assert_cold_navigation_code('ambiguous_event', 'selected_document_navigation_failed')

    def test_competing_document_evidence_keeps_sdk_timeout_generic(self):
        """An unbound failure and a terminal main-document failure contest the SDK timeout."""
        self.assert_cold_navigation_code('competing_timeout', 'selected_document_navigation_failed')

    def test_pending_document_does_not_contest_sdk_timeout(self):
        """Benign CDP request evidence can coexist with a directly witnessed SDK timeout."""
        self.assert_cold_navigation_code('clean_timeout', 'selected_document_navigation_timeout')

    def test_generic_abort_does_not_prove_a_guard_refusal(self):
        """An ERR_ABORTED exception may occur without a bound guard decision."""
        self.assert_cold_navigation_code('bare_aborted', 'selected_document_navigation_failed')

    def test_cleanup_document_failure_remains_generic(self):
        """A late cleanup failure cannot be attached to a completed SDK goto error."""
        self.assert_cold_navigation_code('cleanup_only', 'selected_document_navigation_failed')

    def test_playwright_error_outside_goto_has_no_goto_diagnostic(self):
        """An unrelated Playwright error remains readable as the existing generic receipt."""
        receipt, _, _ = self.browser_failure('response')
        self.assertIsNone(receipt['request_sent'])
        self.assertNotIn('transport_check', receipt)

    def test_browser_document_failure_is_not_a_goto_failure(self):
        """A returned goto without an admitted document has its own safe receipt."""
        receipt, files, public = self.browser_failure('document')
        self.assertIsNone(receipt['request_sent'])
        check = {'stage':'browser_document', 'code':'selected_document_not_confirmed'}
        self.assertEqual(receipt.get('transport_check'), check)
        self.assert_browser_check_in_exports(files, check)

        from engine.selected_card_photo_receipt import require_receipt

        target = {key:receipt[key] for key in ('url','product_id','expected_revision')}
        target.update(observation_id=receipt['starting_observation_id'],
                      positions=[{'number':public['rows'][0]['number']}])
        receipt['transport_check'] = {**check, 'stage':'browser_navigation'}
        with self.assertRaisesRegex(ValueError, 'selected_card_transport_check_invalid'):
            require_receipt({'payload':target}, public, receipt['job_id'], terminal=True)

    def assert_followup_to_proven_no_send(self, *, kind=None, stop_at=None):
        """A new independently authorized job reaches capture after a proven no-send."""
        seeds, source, control, observer, payload = self.prepare(kind=kind, stop_at=stop_at)
        first = self.enqueue(payload)
        self.execute(seeds, control, observer, first)
        public, files = self.exports(control, first)
        earlier = public['rows'][0]['selected_card_photo']
        self.assertEqual(earlier['reason_code'], 'supplier_cooldown' if kind else 'selected_card_cancelled')
        self.assertIs(earlier['request_sent'], False)
        self.assert_export_reason(files, first, earlier)
        operation = self.last_journal_operation(seeds, earlier['operation_id'])
        self.assertEqual(operation['state'], 'resolved')
        self.assertEqual(operation['evidence']['basis'], 'selected_card_proven_presend')
        self.assertEqual(operation['evidence']['selected_photo_job_id'], first)
        self.assertEqual(operation['evidence']['reason_code'], earlier['reason_code'])
        self.assertIs(operation['evidence']['request_sent'], False)
        self.browser.assert_not_called()
        self.render.assert_not_called()
        self.health_now += 61
        observer.stop_at = None
        test_native_photo_checkpoint.NativePhotoCheckpointTests.set_power(control, 'start', 'running')
        app._RESEARCH_STORES.pop(app.RESEARCH_JOB_DIR.resolve())
        payload['expected_revision'] = seeds.store.read_snapshot([seeds.identity])['revision']
        with patch(__name__ + '.KEY', 'new-authorized-selected-card-job'):
            second = self.enqueue(payload)
        self.assertNotEqual(first, second)
        self.use_render_fixture(seeds, source)
        self.execute(seeds, control, observer, second)
        public, files = self.exports(control, second)
        current = public['rows'][0]['selected_card_photo']
        self.assertEqual(current['reason_code'], 'selected_card_observed')
        self.assertNotEqual(earlier['operation_id'], current['operation_id'])
        self.assert_export_reason(files, second, current)
        self.render.assert_called_once()

    def test_new_job_after_cooldown_expiry_can_capture(self):
        """An expired deferral leaves no unknown operation blocking the next job."""
        self.assert_followup_to_proven_no_send(kind='cooldown')

    def test_new_job_after_confirmed_presend_cancel_can_capture(self):
        """A confirmed cancel may close only that point operation before transport."""
        self.assert_followup_to_proven_no_send(stop_at='cancel')

    def last_journal_operation(self, seeds, operation_id):
        """Read the latest native transition for the exact point operation."""
        proof = [row['card_operation'] for row in seeds.store.lookup(seeds.identity)['refresh_attempts']
                 if row.get('card_operation', {}).get('operation_id') == operation_id]
        self.assertTrue(proof)
        return proof[-1]

    def snapshot(self, seeds, source, *, foreign=False, article_role='manufacturer',
                 price=True, stale=False, tampered=False, wrong_photo=False, future_after=False):
        """Generate coherent DOM, dated seller authority and before/after PNG ownership."""
        url = source.url + '/neighbor' if foreign else source.url
        mark = seeds.p.type_mark
        title = source.title
        manufacturer = '9999999' if article_role == 'foreign' else mark
        article_html = (f'<div>Артикул производителя:<br><span itemprop="mpn">{manufacturer}</span></div>'
                        if article_role in {'manufacturer', 'foreign'} else '')
        sku = mark if article_role == 'seller' else 'SELLER789'
        purchase = ('<p><span>145 руб.</span> / шт</p>'
                    '<input type="number" name="quantity" value="1" data-price="145">'
                    '<button>Купить</button>' if price else '<p>Цена по запросу</p>')
        html = (f'<main itemscope itemtype="https://schema.org/Product"><h1>{title}</h1>'
                f'{article_html}<span itemprop="sku">{sku}</span>{purchase}</main>')
        owned = http_card._neutral_owner(html, url)
        self.assertIsNotNone(owned)
        offset = -60 if stale else 0
        stamp = time.time() + offset

        def frame(epoch):
            """Persist an immutable simulated DOM observation with its exact frame reference."""
            value = dict(version=1, role='main_card_facts', kind='complete', missing_fields=[],
                         document_url=url, requested_url=url, document_title=title,
                         main_title=owned['title'], article=owned['article'], owner_text=owned['text'],
                         purchase_text='', body=owned['text'], owner_bound=True, owner_truncated=False,
                         body_truncated=False, observed_at=epoch, control_captions=[])
            value['rendered_source'] = http_card.save_rendered_dom(html, value, url)
            path = seeds.root / 'main_facts' / (uuid4().hex + '.json')
            path.parent.mkdir(exist_ok=True)
            data = json.dumps(value, ensure_ascii=False).encode()
            path.write_bytes(data)
            return value, dict(ref=str(path.relative_to(seeds.root)),
                               sha256=hashlib.sha256(data).hexdigest(), observed_at=epoch)

        before, first = frame(stamp)
        photo = seeds.root / 'fixture-current.png'
        Image.new('RGB', (32, 24), 'white').save(photo)
        context = dict(version=1, role='review_context', filename=photo.name,
                       sha256=hashlib.sha256(photo.read_bytes()).hexdigest(), url=url,
                       captured_at=time.time()+offset, width=32, height=24, document_width=32,
                       document_height=24, truncated=False)
        after, second = frame(time.time()+offset+(20 if future_after else 0))
        rendered = http_card.rendered_source(before, first, after=after, after_facts=second, context=context)
        if price:
            self.assertTrue(http_card.rendered_photo_valid(rendered, context, str(photo)))
        if tampered:
            rendered = dict(rendered, record_sha256='0' * 64)
        if wrong_photo:
            Image.new('RGB', (32, 24), 'black').save(photo)
        identity = rendered_identity(url, url, title, owned['article'], mark, seeds.p.name,
                                     source.supplier_host, observed_at=stamp)
        identity['rendered_source'] = rendered
        facts = dict(url=url, requested_url=source.url, supplier_host=source.supplier_host,
                     expected_type_mark=mark, expected_name=seeds.p.name, expected_unit=seeds.p.unit,
                     expected_qty=seeds.p.qty, text=owned['text'], purchase_text='', title=title,
                     main_title=title, page_article=owned['article'], identity_evidence=identity, adapter={},
                     roll_length=None, captured_at=stamp, main_facts=first, rendered_source=rendered,
                     readiness_kind='complete', missing_fields=[], document_body=owned['text'],
                     screenshot_context=str(photo), context_capture_evidence=context,
                     context_capture_review_reason='', capture_transport='rendered',
                     seller_reference_snapshot=whitelist.capture_seller_reference(url, stamp))
        return CardSnapshot.create(facts, time.monotonic()+30)

    def test_stock_missing_saved_article_proves_numeric_article_in_cold_capture(self):
        """One owned fresh primary numeric article can complete an otherwise comparable stock selection."""
        self.assert_missing_saved_article_capture(explicit=False)

    def test_explicit_missing_saved_article_proves_numeric_article_in_cold_capture(self):
        """One scoped child with fresh manufacturer proof can become the current observation and qualify for KAC."""
        self.assert_missing_saved_article_capture(explicit=True)

    def assert_missing_saved_article_capture(self, *, explicit: bool):
        """Run the stock or explicit path through cold price, coverage, photo and normal KAC."""
        seeds, source, control, observer, payload = self.prepare(
            missing_article=True, native_article=True, pending=explicit)
        self.assertEqual(source.manufacturer_code, '')
        before = seeds.store.lookup(seeds.identity)
        self.use_render_fixture(seeds, source)
        if explicit:
            parent = self.last_journal_operation(seeds, 'b' * 32)
            body = self.explicit_request(payload)
            approved = self.enqueue_explicit(body)
            job = approved['job_id']
        else:
            job = self.enqueue(payload)
        ack = self.execute(seeds, control, observer, job)
        self.assertEqual(ack['state'], 'done')
        public, files = self.exports(control, job)
        row, = public['rows']
        receipt = row['selected_card_photo']
        self.assertEqual(receipt['reason_code'], 'selected_card_observed', receipt)
        if explicit:
            self.assertEqual(receipt['operation_id'], approved['operation_id'])
            self.assertEqual(receipt['explicit_authority']['grant_id'], approved['grant_id'])
            self.assertEqual(self.last_journal_operation(seeds, 'b' * 32), parent)
            self.assertEqual(self.last_journal_operation(seeds, approved['operation_id'])['state'], 'resolved')
            self.assertEqual(self.enqueue_explicit(body), approved)
            self.assertIsNone(control.claim('fixture-runner', SEAL))
            self.assert_explicit_workbooks(files, approved, price=145)
        self.render.assert_called_once()
        self.assertEqual(receipt['observation']['amount'], 145)
        self.assertEqual(receipt['observation']['sale_unit'], 'шт')
        self.assertEqual([offer['url'] for offer in row['offers']], [source.url])
        self.assert_export_reason(files, job, receipt)
        current = seeds.store.lookup(seeds.identity)
        after_heads = {head['host']: head['current'] for head in current['heads']}
        for head in before['heads']:
            if head['host'] != source.supplier_host:
                self.assertEqual(after_heads[head['host']], head['current'])
                self.assertEqual(current['coverage'][head['host']], before['coverage'][head['host']])
        fresh = after_heads[source.supplier_host]
        self.assertEqual(fresh['manufacturer_code'], '3526210')
        self.assertEqual(fresh['observation_id'], receipt['operation_id'])
        self.assertEqual(current['coverage'][source.supplier_host]['observation_id'], receipt['operation_id'])
        self.assertEqual(current['coverage'][source.supplier_host]['observed_at'], fresh['observed_at'])
        self.assertEqual(current['coverage'][source.supplier_host]['product_presence'], 'observed')
        self.assertEqual(current['acquisition']['status'], 'done')
        photo = next(raw for name, raw in files.items() if name.endswith('.png'))
        self.assertEqual(hashlib.sha256(photo).hexdigest(), receipt['observation']['image_sha256'])
        with ZipFile(BytesIO(files['supplier-research-package.zip'])) as archive:
            packed_workbook = archive.read('supplier-research-summary.xlsx')
            self.assertTrue(any(archive.read(name) == photo for name in archive.namelist() if name.endswith('.png')))
        for raw in (files['supplier-research-summary.xlsx'], packed_workbook):
            book = load_workbook(BytesIO(raw))
            try:
                _, saved_offer = list(book['Предложения'].values)
                self.assertIn(source.url, saved_offer)
                self.assertEqual((saved_offer[11], saved_offer[12]), ('шт', 145))
            finally:
                book.close()
        self.assert_stock_kac(seeds, payload['position'])

    def assert_stock_kac(self, seeds, position):
        """Build and download a real final KAC from the newly complete three-offer fixture."""
        from engine import pipeline

        output = seeds.root / 'build-output'
        output.mkdir()
        control = RunnerControl(seeds.root / 'build-control', SEAL, lease_seconds=1800)
        test_native_photo_checkpoint.NativePhotoCheckpointTests.set_power(control, 'start', 'running')
        with (patch.object(app, '_runner_store', return_value=control),
              patch.object(app, 'OUTPUT_DIR', output), patch.object(pipeline, 'OUTPUT_DIR', output)):
            response = self.http('POST', '/build', dict(object_name='Проверка точного артикула',
                                 use_tsn=False, skip_search=True, positions=[position]))
            self.assertEqual(response.status_code, 200, response.text)
            job = response.json()['job_id']
            claim = control.claim('fixture-runner', SEAL)
            self.assertEqual(claim['job_id'], job)
            runner = NativeResearchRunner(seeds.root / 'build-runner', DirectControl(control), app, heartbeat_seconds=1000)
            ack = runner.execute(claim, SEAL)
            self.assertEqual(ack['state'], 'done', control.public(job))
        test_native_photo_checkpoint.NativePhotoCheckpointTests.set_power(control, 'stop', 'stopped')
        cold = RunnerControl(control.root, SEAL)
        with (patch.object(app, '_catalogue_store', side_effect=AssertionError('cold catalogue access')),
              patch.object(app, '_runner_store', return_value=cold)):
            state = self.http('GET', f'/jobs/{job}').json()
            self.assertEqual(state['status'], 'done', state)
            self.assertEqual(len(state['downloads']), 4)
            artifact = self.http('GET', f'/jobs/{job}/download/kac')
            self.assertEqual(artifact.status_code, 200)
        book = load_workbook(BytesIO(artifact.content))
        try:
            content = {str(cell.value) for sheet in book for row in sheet for cell in row}
            self.assertTrue(all(any(inn in value for value in content)
                                for inn in ('7707083893', '7842224734', '7708503727')))
        finally:
            book.close()
        self.render.assert_called_once()

    def missing_article_rejection(self, *, role='manufacturer', price=True, wrong_url=False,
                                  stale=False, tampered=False, wrong_photo=False, future_after=False):
        """Assert no new head, coverage, or exported price/photo after this exact render refuses."""
        seeds, source, control, observer, payload = self.prepare(missing_article=True, native_article=True)
        before = seeds.store.lookup(seeds.identity)
        self.use_render_fixture(seeds, source, foreign=wrong_url, article_role=role, price=price,
                                stale=stale, tampered=tampered, wrong_photo=wrong_photo, future_after=future_after)
        job = self.enqueue(payload)
        self.execute(seeds, control, observer, job)
        self.render.assert_called_once()
        public, files = self.exports(control, job)
        row, = public['rows']
        receipt = row['selected_card_photo']
        self.assertIn(receipt['reason_code'], {'selected_card_publication_refused',
                                              'selected_card_photo_unconfirmed'})
        self.assertIsNone(receipt['request_sent'])
        self.assertIsNotNone(receipt['operation_id'])
        self.assertEqual(row['offers'], [])
        self.assertFalse(any(name.endswith('.png') for name in files))
        after = seeds.store.lookup(seeds.identity)
        self.assertEqual(after['heads'], before['heads'])
        self.assertEqual(after['coverage'], before['coverage'])
        self.assert_export_reason(files, job, receipt)

    def photo_proof_refusal(self, stage: str, code: str, *, boundary: str,
                            entered: bool = True, published: bool = False):
        """Drive one owned child and verify its refusal against the exact native write and cold artifacts."""
        from engine.search.catalogue_images import CatalogueImageStore

        seeds, source, control, observer, payload = self.prepare(
            missing_article=True, native_article=True, pending=True)
        parent = self.last_journal_operation(seeds, 'b' * 32)
        old = seeds.store.lookup(seeds.identity)
        self.use_render_fixture(seeds, source, wrong_photo=boundary == 'frame')
        with ExitStack() as stack:
            if boundary == 'publication':
                stack.enter_context(patch.object(
                    CatalogueImageStore, 'retain', side_effect=OSError('private fixture image fault')))
            if boundary == 'current_proof':
                stack.enter_context(patch('engine.selected_card_photo.proof_ready', return_value=False))
            if boundary == 'capture':
                def no_result(_browser, url, *_args, **_kwargs):
                    """Model a renderer with no result, independently of admitted transport."""
                    if entered:
                        transport_started('supplier_navigation', url)
                    return None

                self.render.side_effect = no_result
            body = self.explicit_request(payload)
            granted = self.enqueue_explicit(body)
            job = granted['job_id']
            self.assertEqual(self.execute(seeds, control, observer, job)['state'], 'done')
        self.render.assert_called_once()
        public, files = self.exports(control, job)
        row, = public['rows']
        receipt = row['selected_card_photo']
        self.assertEqual(receipt, observer.receipts[-1])
        self.assertNotIn('photo_check', observer.receipts[-2])
        self.assertEqual(receipt['reason_code'], 'selected_card_photo_unconfirmed')
        self.assertEqual(receipt['operation_id'], granted['operation_id'])
        self.assertIs(receipt['request_sent'], None if entered else False)
        self.assertEqual(row['offers'], [])
        self.assertEqual(row['candidates'], [])
        self.assertEqual(set(files), {'supplier-research-package.zip', 'supplier-research-summary.xlsx'})
        self.assertNotIn('private fixture image fault', json.dumps(public))
        self.assertEqual(self.last_journal_operation(seeds, 'b' * 32), parent)
        child = self.last_journal_operation(seeds, granted['operation_id'])
        new = seeds.store.lookup(seeds.identity)
        if published:
            self.assertEqual(child['state'], 'resolved')
            self.assertIn(granted['operation_id'], {head['current']['observation_id'] for head in new['heads']})
        else:
            self.assertEqual(child['state'], 'pending')
            self.assertEqual(new['heads'], old['heads'])
            self.assertEqual(new['coverage'], old['coverage'])
        self.assertEqual(receipt.get('photo_check'), {'stage': stage, 'code': code})
        self.assert_export_reason(files, job, receipt)
        self.assert_explicit_workbooks(files, granted)
        self.assertEqual(self.enqueue_explicit(body), granted)
        self.assertIsNone(control.claim('fixture-runner', SEAL))
        return public, control, granted

    def test_failed_fresh_photo_binding_reaches_cold_reports(self):
        """Keep the exact fresh-frame validation failure and an unresolved native child."""
        self.photo_proof_refusal('fresh_frame', 'photo_frame_binding_unverified', boundary='frame')

    def test_uncaptured_native_image_reaches_cold_reports(self):
        """Distinguish a missing native image from valid fresh-frame evidence and a catalogue write."""
        self.photo_proof_refusal('native_publication', 'photo_native_image_not_captured', boundary='publication')

    def test_no_capture_result_with_admitted_transport_stays_unknown(self):
        """Retain the no-result boundary with unknown delivery and no native quote."""
        self.photo_proof_refusal('capture_return', 'photo_capture_result_missing', boundary='capture')

    def test_missing_capture_transport_boundary_has_separate_code(self):
        """Keep the absent native transport callback separate from an admitted no-result capture."""
        self.photo_proof_refusal('capture_return', 'photo_capture_transport_unconfirmed',
                                 boundary='capture', entered=False)

    def test_current_proof_failure_preserves_existing_native_write(self):
        """Explain the late refusal while preserving the original resolved observation and no cold offer."""
        self.photo_proof_refusal('current_offer', 'photo_current_proof_unverified',
                                 boundary='current_proof', published=True)

    def test_photo_check_rejects_mismatched_cold_receipts_and_accepts_legacy(self):
        """Keep old optional receipts readable and reject unbound or fabricated diagnostics at CONTROL."""
        from copy import deepcopy
        from engine.runner_control import DispatchError

        public, control, granted = self.photo_proof_refusal(
            'capture_return', 'photo_capture_result_missing', boundary='capture')
        job = granted['job_id']
        with control.tx() as database:
            request = dict(database.execute('SELECT input,snapshot FROM dispatch WHERE id=?', (job,)).fetchone())
        original = json.loads(request['snapshot'])
        old = deepcopy(original)
        del old['rows'][0]['selected_card_photo']['photo_check']
        control._selected_photo_receipt(dict(request, snapshot=json.dumps(old)), old, job, terminal=True)
        for changes in (
            {'photo_check': {'stage': 'current_offer', 'code': 'photo_capture_result_missing'}},
            {'photo_check': {'stage': 'capture_return', 'code': 'private fault detail'}},
            {'photo_check': {'stage': 'capture_return', 'code': 'photo_capture_result_missing', 'extra': 'invalid'}},
            {'reason_code': 'selected_card_processing_failed'},
            {'request_sent': False},
            {'operation_id': '0' * 32},
            {'job_id': '0' * 12},
        ):
            with self.subTest(changes=changes):
                forged = deepcopy(original)
                forged['rows'][0]['selected_card_photo'].update(changes)
                with self.assertRaises(DispatchError):
                    control._selected_photo_receipt(request, forged, job)
        with self.assertRaises(DispatchError):
            control._selected_photo_receipt(dict(request, snapshot=None), original, job)
        self.assertEqual(public['job_id'], job)

    def test_saved_photo_check_survives_lost_terminal_checkpoint_ack(self):
        """Recover the same diagnostic from a genuinely drained checkpoint without rerunning the child."""
        from engine.runner_partial_publication import recover_drained_report
        from engine.selected_card_photo import PointCheckpointFailed

        seeds, source, control, observer, payload = self.prepare(
            missing_article=True, native_article=True, pending=True, stop_at='lost_photo_check_ack')
        parent = self.last_journal_operation(seeds, 'b' * 32)
        self.use_render_fixture(seeds, source, wrong_photo=True)
        body = self.explicit_request(payload)
        granted = self.enqueue_explicit(body)
        job = granted['job_id']
        with self.assertRaises(PointCheckpointFailed):
            self.execute(seeds, control, observer, job)
        self.assertEqual(self.enqueue_explicit(body), granted)
        with control.tx() as database:
            database.execute('UPDATE dispatch SET lease=0 WHERE id=?', (job,))
        self.assertEqual(control.public(job)['dispatch_state'], 'uncertain')
        test_native_photo_checkpoint.NativePhotoCheckpointTests.set_power(control, 'stop', 'stopped')
        cold = RunnerControl(control.root, SEAL)
        with patch.object(app, '_catalogue_store', side_effect=AssertionError('cold catalogue access')):
            recover_drained_report(cold)
            public, files = self.exports(control, job)
        self.assertEqual(public['recovered_report_status'], 'ready')
        self.assertEqual(public['dispatch_state'], 'uncertain')
        row, = public['rows']
        receipt = row['selected_card_photo']
        self.assertEqual(receipt, observer.receipts[-1])
        self.assertEqual(receipt.get('photo_check'), {
            'stage': 'fresh_frame', 'code': 'photo_frame_binding_unverified'})
        self.assertEqual(receipt['operation_id'], granted['operation_id'])
        self.assertIsNone(receipt['request_sent'])
        self.assertEqual(set(files),
                         {'supplier-research-partial-package.zip', 'supplier-research-partial-summary.xlsx'})
        self.assert_export_reason({
            'supplier-research-summary.xlsx': files['supplier-research-partial-summary.xlsx'],
            'supplier-research-package.zip': files['supplier-research-partial-package.zip'],
        }, job, receipt)
        self.assertEqual(self.last_journal_operation(seeds, 'b' * 32), parent)
        self.assertEqual(self.last_journal_operation(seeds, granted['operation_id'])['state'], 'pending')
        self.assertIsNone(control.claim('fixture-runner', SEAL))
        self.render.assert_called_once()

    def test_title_only_numeric_article_cannot_replace_current(self):
        """The right code in the main title and URL is insufficient without manufacturer ownership."""
        self.missing_article_rejection(role='title')

    def test_seller_numeric_sku_cannot_replace_current(self):
        """The manufacturer role cannot be inferred from an equal shop SKU."""
        self.missing_article_rejection(role='seller')

    def test_foreign_manufacturer_article_cannot_replace_current(self):
        """A foreign explicit manufacturer article wins over an exact-looking title."""
        self.missing_article_rejection(role='foreign')

    def test_foreign_source_cannot_confirm_missing_saved_article(self):
        """Correct manufacturer identity on a different document cannot update the selected URL."""
        self.missing_article_rejection(wrong_url=True)

    def test_previous_matching_capture_cannot_supply_fresh_article(self):
        """Matching owned bytes before the fenced navigation cannot qualify this new operation."""
        self.missing_article_rejection(stale=True)

    def test_unverified_owner_bytes_cannot_supply_fresh_article(self):
        """Valid-looking catalogue facts without their exact retained DOM cannot be published."""
        self.missing_article_rejection(tampered=True)

    def test_future_photo_bracket_cannot_supply_fresh_article(self):
        """An otherwise credible PNG cannot bind to a frame from after the operation's present."""
        self.missing_article_rejection(future_after=True)

    def test_changed_png_cannot_replace_current_when_article_is_confirmed(self):
        """A matching owned article never authorizes retaining pixels different from their source hash."""
        self.missing_article_rejection(wrong_photo=True)

    def test_missing_price_cannot_replace_current_when_article_is_confirmed(self):
        """Manufacturer identity and pixels cannot overwrite the saved amount with quote-only evidence."""
        self.missing_article_rejection(price=False)

    def test_missing_saved_article_requires_native_article_identity(self):
        """The former legacy type mark is insufficient to start a new missing-article capture."""
        self.refusal('missing_legacy_article', 'selected_card_unqualified')

    def test_exact_capture_and_png_reach_both_cold_workbooks(self):
        """Capture a changed current price by the native producer and report only that exact card."""
        seeds, source, control, observer, payload = self.prepare()

        def render(_browser, url, *_args, **_kwargs):
            """Enter the same transport callback as Browser.page, then return controlled render bytes."""
            transport_started('supplier_navigation', url)
            return self.snapshot(seeds, source)

        self.render.side_effect = render
        job = self.enqueue(payload)
        ack = self.execute(seeds, control, observer, job)
        self.assertEqual(ack['state'], 'done')
        self.render.assert_called_once()
        public, files = self.exports(control, job)
        row, = public['rows']
        value = row['selected_card_photo']
        self.assertEqual(value['reason_code'], 'selected_card_observed', value)
        self.assertEqual(value['observation']['amount'], 145)
        self.assertEqual(value['observation']['sale_unit'], 'шт')
        self.assertEqual(value, observer.receipts[-1])
        self.assertEqual([offer['url'] for offer in row['offers']], [source.url])
        self.assertTrue(row['offers'][0]['screenshot_context'].startswith(f'/runner-results/{job}/'))
        self.assert_export_reason(files, job, value)
        with ZipFile(BytesIO(files['supplier-research-package.zip'])) as archive:
            photos = [name for name in archive.namelist() if name.endswith('.png')]
            self.assertTrue(photos)
            self.assertTrue(all(hashlib.sha256(archive.read(photo)).hexdigest()==value['observation']['image_sha256']
                                for photo in photos))

    def test_cancel_under_native_writer_never_changes_price_head(self):
        """Cancel after preflight while the native writer is already held, then prove no price append."""
        seeds, source, control, observer, payload = self.prepare()
        self.use_render_fixture(seeds, source)
        job = self.enqueue(payload)
        self.interrupt_writer(seeds, control, job, cancel=True)
        ack = self.execute(seeds, control, observer, job)
        self.assertEqual(ack['state'], 'cancelled')
        self.assertEqual(seeds.store.current_recorded_product(seeds.identity.key, source.observation_id)['heads'][0]
                         ['current']['raw_amount'], 130)
        public, files = self.exports(control, job)
        receipt = public['rows'][0]['selected_card_photo']
        self.assertEqual(receipt['reason_code'], 'selected_card_cancelled')
        self.assertIsNone(receipt['request_sent'])
        self.assert_export_reason(files, job, receipt)

    def test_lost_lease_under_native_writer_never_changes_price_head(self):
        """An expired same-fence lease after the writer starts cannot publish the new quote."""
        from engine.selected_card_photo import PointCheckpointFailed

        seeds, source, control, observer, payload = self.prepare()
        self.use_render_fixture(seeds, source)
        job = self.enqueue(payload)
        self.interrupt_writer(seeds, control, job, cancel=False)
        with self.assertRaises(PointCheckpointFailed):
            self.execute(seeds, control, observer, job)
        self.assertIsNotNone(seeds.store.current_recorded_product(seeds.identity.key, source.observation_id))
        self.assert_recovered_unknown(control, job)

    def interrupt_writer(self, seeds, control, job, *, cancel):
        """Inject a real CONTROL state change before the native transaction's final fence."""
        append = seeds.store.append_observation

        def interrupt(*args, **kwargs):
            """Change CONTROL while the writer callback is invoked inside BEGIN IMMEDIATE."""
            confirm = kwargs['confirm_point_locked']

            def changed_control():
                """Revoke this one execution's valid admission at the exact write boundary."""
                if cancel:
                    control.cancel(job)
                else:
                    with control.tx() as database:
                        database.execute('UPDATE dispatch SET lease=0 WHERE id=?', (job,))
                confirm()

            return append(*args, **{**kwargs, 'confirm_point_locked': changed_control})
        self.enterContext(patch.object(seeds.store, 'append_observation', side_effect=interrupt))

    def use_render_fixture(self, seeds, source, *, foreign=False, article_role='manufacturer',
                           price=True, stale=False, tampered=False, wrong_photo=False, future_after=False):
        """Deliver an exact native transport callback and synthetic same-generation page content."""
        def render(_browser, url, *_args, **_kwargs):
            """Use the production transport callback before returning fixture render bytes."""
            transport_started('supplier_navigation', url)
            return self.snapshot(seeds, source, foreign=foreign, article_role=article_role,
                                 price=price, stale=stale, tampered=tampered,
                                 wrong_photo=wrong_photo, future_after=future_after)
        self.render.side_effect = render

    def test_foreign_redirect_cannot_publish_new_head(self):
        """Reject a different canonical observed URL before any catalogue append."""
        seeds, source, control, observer, payload = self.prepare()
        self.use_render_fixture(seeds, source, foreign=True)
        job = self.enqueue(payload)
        self.execute(seeds, control, observer, job)
        self.assertIsNotNone(seeds.store.current_recorded_product(seeds.identity.key, source.observation_id))
        urls = {head['url'] for head in seeds.store.lookup(seeds.identity)['heads']}
        self.assertNotIn(source.url + '/neighbor', urls)
        public, files = self.exports(control, job)
        row = public['rows'][0]
        self.assertEqual(row['selected_card_photo']['reason_code'], 'selected_card_publication_refused')
        self.assertEqual(row['offers'], [])
        self.assert_export_reason(files, job, row['selected_card_photo'])

    def test_unknown_checkpoint_ack_never_opens_browser_or_replays(self):
        """A lost ACK can leave a reserved receipt, never transport or a second dispatch."""
        self.assert_lost_checkpoint_is_unknown()

    def test_missing_saved_article_lost_ack_never_opens_browser(self):
        """A newly admitted missing-article command cannot replay a lost reservation ACK."""
        self.assert_lost_checkpoint_is_unknown(missing_article=True)

    def assert_lost_checkpoint_is_unknown(self, *, missing_article=False):
        """Prove the ownership journal holds a pending operation and reopens cold without a quote."""
        from engine.selected_card_photo import PointCheckpointFailed

        seeds, _source, control, observer, payload = self.prepare(
            stop_at='lost_ack', missing_article=missing_article, native_article=missing_article)
        job = self.enqueue(payload)
        with self.assertRaises(PointCheckpointFailed):
            self.execute(seeds, control, observer, job)
        self.browser.assert_not_called()
        self.render.assert_not_called()
        operation = self.last_journal_operation(seeds, observer.receipts[-1]['operation_id'])
        self.assertEqual(operation['state'], 'pending')
        self.assertEqual(self.http('POST', '/research/cards/selected-photo', payload).json(), {'job_id': job})
        with control.tx() as database:
            database.execute('UPDATE dispatch SET lease=0 WHERE id=?', (job,))
        self.assert_recovered_unknown(control, job)

    def assert_recovered_unknown(self, control, job):
        """Use the native drain and recovery path with no catalogue reads after confirmed stop."""
        from engine.runner_partial_publication import recover_drained_report

        pending = control.public(job)
        self.assertEqual(pending['dispatch_state'], 'uncertain')
        test_native_photo_checkpoint.NativePhotoCheckpointTests.set_power(control, 'stop', 'stopped')
        cold = RunnerControl(control.root, SEAL)
        with patch.object(app, '_catalogue_store', side_effect=AssertionError('cold catalogue access')):
            recover_drained_report(cold)
            public = self.http('GET', f'/research/{job}').json()
            files = {item['content_type']: self.http('GET', item['url']).content for item in public['downloads']}
        self.assertEqual(public['recovered_report_status'], 'ready', public)
        self.assertEqual(public['rows'][0]['offers'], [])
        receipt = public['rows'][0]['selected_card_photo']
        self.assertIsNotNone(receipt['operation_id'])
        self.assertEqual(receipt['reason_code'], 'transport_outcome_unknown')
        self.assert_export_reason({
            'supplier-research-summary.xlsx': files['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'],
            'supplier-research-package.zip': files['application/zip'],
        }, job, receipt)

    def test_locally_visible_cancel_before_commit_rolls_back_new_observation(self):
        """Cancel after the write statements under the writer and prove the prior head survives."""
        seeds, source, control, observer, payload = self.prepare()
        self.use_render_fixture(seeds, source)
        job = self.enqueue(payload)
        connection = seeds.store._connection

        @contextmanager
        def monitor(write=False):
            """Inject cancellation into the real SQLite transaction after head replacement starts."""
            with connection(write) as database:
                if write:
                    database.set_trace_callback(cancel_at_head)
                try:
                    yield database
                finally:
                    if write:
                        database.set_trace_callback(None)

        def cancel_at_head(statement):
            """Signal exactly the instant of the fresh head write, without another CONTROL round trip."""
            if statement.startswith('INSERT OR REPLACE INTO heads'):
                app.RESEARCH_JOBS[job]['cancel_requested'] = True

        with patch.object(seeds.store, '_connection', side_effect=monitor):
            ack = self.execute(seeds, control, observer, job)
        self.assertEqual(ack['state'], 'cancelled')
        self.assertIsNotNone(seeds.store.current_recorded_product(seeds.identity.key, source.observation_id))
        public, files = self.exports(control, job)
        receipt = public['rows'][0]['selected_card_photo']
        self.assertEqual(receipt['reason_code'], 'selected_card_cancelled')
        self.assertIsNone(seeds.store.resolve_observation(seeds.identity.key, receipt['operation_id']))
        self.assert_export_reason(files, job, receipt)
