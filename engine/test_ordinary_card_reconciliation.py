"""Exact pending-card evidence and native one-shot queue; private SQLite only."""
import hashlib
import json
from pathlib import Path
from contextlib import closing
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from .ordinary_card_reconciliation import cards, read_catalogue, KIND, validate_result, validate_selection
from .runner_control import RunnerControl, DispatchError
from .runner_protocol import digest, ProtocolError, ORDINARY_CARD_CHECKPOINTS
from .runner_executor import NativeResearchRunner, DirectControl, RunnerExecutionError
from .search.catalogue import CatalogueStore, ProductIdentity, SourceObservation, ImageEvidence

ACTOR = 'server-basic:fixture'


class ReconciliationTests(unittest.TestCase):
    """Exercise genuine dispatch and journal bindings without supplier or provider APIs."""

    def setUp(self):
        """Seed an ordinary reservation and its sealed terminal checkpoint in private stores."""
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.now = [time.time()]
        self.control = RunnerControl(self.root/'control', 'a'*64, clock=self.clock)
        self.position = dict(number=72, name='Cable fixture', type_mark='ABC123', qty=1, unit='м', is_unique=False)
        self.request = dict(positions=[self.position], acquisition_mode='missing_data')
        self.origin = self.control.enqueue(self.request, 'original-request-fixture', ACTOR)
        with self.control.tx() as db:
            db.execute("UPDATE lifecycle SET phase='RUNNING'")
        claim = self.control.claim('fixture-runner', self.control.seal)
        self.control.begin(self.origin, claim['lease_token'], claim['fence'])
        self.catalogue = CatalogueStore(self.root/'catalogue.sqlite3')
        self.identity = ProductIdentity('article', 'ABC123', 'Maker')
        self.admission = self.catalogue.acquire_unknown(self.identity, ['shop.test'], owner=self.origin)
        self.operation = 'c'*32
        self.url = 'https://shop.test/card'
        self.selection = dict(version=1, job_id=self.origin, fence=claim['fence'], position_index=0,
                              position_number=72, generation=self.admission.generation,
                              product_id=self.identity.key, operation_id=self.operation,
                              host='shop.test', url=self.url, url_sha256=hashlib.sha256(self.url.encode()).hexdigest())
        self.catalogue.card_operation(self.identity.key, 'shop.test', self.url, operation_id=self.operation,
                                      acquisition=self.admission,
                                      evidence=dict(job_id=self.origin, generation=self.admission.generation))
        snapshot = dict(job_id=self.origin, status='error', rows=[dict(index=0, number=72,
                        catalogue_product_id=self.identity.key)], configured_hosts=['shop.test'],
                        **{ORDINARY_CARD_CHECKPOINTS: [self.selection]})
        self.control.complete(self.origin, claim['lease_token'], claim['fence'], [], snapshot, 'error')

    def clock(self):
        """Return the deterministic private dispatch clock without altering source dates."""
        return self.now[0]

    def publish(self):
        """Append one genuine same-operation native observation to the synthetic catalogue."""
        stamp = time.time()
        text = 'Cable ABC123\n100 RUB\nЦена за 1 м'
        observation = SourceObservation(self.operation, self.identity, 'shop.test', self.url, self.url,
            stamp, 'supplier_http', 'Cable ABC123', 'ABC123', text, hashlib.sha256(text.encode()).hexdigest(),
            100, 'RUB', 'included', 'м', 1, None, '', 'in_stock', 'observed', 'Seller', '7842224734',
            ImageEvidence(self.operation, self.url, stamp, 'missing', error='fixture'), 'raw_source_v1')
        self.catalogue.append_observation(self.identity.key, observation, acquisition=self.admission)

    def queue_claim(self):
        """Admit exactly the server-derived read-only request through normal CONTROL claim."""
        view = cards(self.control, self.origin, ACTOR, self.operation, enqueue=True)
        return self.control.claim('fixture-runner', self.control.seal), view

    def execute(self, client=None):
        """Run the real executor against a private BASE_DIR; no native app is needed."""
        from . import config
        claim, view = self.queue_claim()
        runner = NativeResearchRunner(self.root/'runner', client or DirectControl(self.control),
                                      SimpleNamespace(), clock=self.clock)
        with patch.object(config, 'BASE_DIR', self.root):
            runner.execute(claim, self.control.seal)
        return cards(self.control, self.origin, ACTOR, self.operation), runner, claim

    def test_get_owner_and_no_queue(self):
        """A valid no-request read has no dispatch/power side effect; foreign actors cannot inspect."""
        before = self.control.power_demand()
        self.assertEqual(cards(self.control, self.origin, ACTOR)['cards'][0]['status'], 'not_requested')
        self.assertEqual(self.control.power_demand(), before)
        for enqueue in (False, True):
            with self.assertRaises(DispatchError):
                cards(self.control, self.origin, 'server-basic:other', self.operation, enqueue=enqueue)

    def test_exact_no_observation_is_unknown_not_presend(self):
        """A reservation without an observation establishes no no-send or new check claim."""
        before = self.catalogue.path.read_bytes()
        self.assertEqual(read_catalogue(self.catalogue.path, self.selection)['outcome'], 'no_observation')
        self.assertEqual(self.catalogue.path.read_bytes(), before)
        foreign = dict(self.selection, generation=self.selection['generation']+1)
        self.assertEqual(read_catalogue(self.catalogue.path, foreign)['outcome'], 'journal_mismatch')

    def test_present_and_same_key_cold_result(self):
        """A true native saved observation completes once, survives restart, and avoids a second queue."""
        self.publish()
        before = self.catalogue.path.read_bytes()
        result, runner, claim = self.execute()
        self.assertEqual(result['status'], 'done')
        self.assertEqual(result['result']['outcome'], 'observation_present')
        self.assertEqual(self.catalogue.path.read_bytes(), before)
        cold = RunnerControl(self.control.root, self.control.seal, clock=self.clock)
        again = cards(cold, self.origin, ACTOR, self.operation, enqueue=True)
        self.assertEqual(again, result)
        self.assertEqual(cold.power_demand()['queued'], 0)
        with self.assertRaises(RunnerExecutionError):
            runner.execute(claim, self.control.seal)

    def test_missing_database_closes_without_false_observation(self):
        """Known read refusal is an acknowledged unavailable result, never a stuck paid-like execution."""
        self.catalogue.path.unlink()
        result, _, _ = self.execute()
        self.assertEqual(result['result']['outcome'], 'evidence_unavailable')
        self.assertEqual(self.control.power_demand()['blockers'], 0)

    def test_no_generic_enqueue_or_foreign_receipt(self):
        """Only origin-derived intake may queue this command; worker receipts cannot change selectors."""
        with self.assertRaises(DispatchError):
            self.control.enqueue(dict(version=1, kind=KIND, payload=self.selection), 'forged-request-123456', ACTOR)
        with self.assertRaises(ProtocolError):
            validate_result(dict(origin_job_id=self.origin, operation_id='e'*32,
                                 outcome='no_observation', observation_id=None), self.selection)

    def test_unknown_ack_never_replays_and_expires_readonly_blocker(self):
        """An ACK loss preserves uncertainty but cannot hold power forever for this read-only kind."""
        control = self.control
        class LostAck(DirectControl):
            """Apply completion on real CONTROL then lose only the client acknowledgement."""
            def action(self, job, action, token, fence, **fields):
                """Inject a transport failure only after the genuine terminal commit."""
                result = super().action(job, action, token, fence, **fields)
                if action == 'complete':
                    raise OSError('fixture ACK lost')
                return result
        with self.assertRaises(OSError):
            self.execute(LostAck(control))
        self.assertEqual(cards(control, self.origin, ACTOR, self.operation)['status'], 'done')
        self.assertEqual(cards(control, self.origin, ACTOR, self.operation, enqueue=True)['status'], 'done')

    def test_unknown_before_commit_releases_only_readonly_after_expiry(self):
        """Queue remains blocked until the read lease expires; unrelated research uncertainty still blocks."""
        claim, view = self.queue_claim()
        self.control.begin(claim['job_id'], claim['lease_token'], claim['fence'])
        self.assertEqual(self.control.power_demand()['stop_blockers'], 1)
        self.now[0] += 31
        demand = self.control.power_demand()
        self.assertEqual((demand['blockers'], demand['stop_blockers']), (0, 0))
        self.assertEqual(cards(self.control, self.origin, ACTOR, self.operation, enqueue=True)['status'], 'uncertain')
        other = self.control.enqueue(self.request, 'other-ordinary-fixture', ACTOR)
        acquired = self.control.claim('fixture-runner', self.control.seal)
        self.control.begin(other, acquired['lease_token'], acquired['fence'])
        self.now[0] += 31
        self.assertEqual(self.control.power_demand()['stop_blockers'], 1)

    def test_cancelled_read_closes_normally(self):
        """A real post-begin cancellation completes cancelled without publishing a result."""
        class CancelAfterBegin(DirectControl):
            """Cancel only the synthetic dispatch after its native begin acknowledgement."""
            def action(self, job, action, token, fence, **fields):
                """Use the normal CONTROL cancellation path, not a fabricated heartbeat reply."""
                result = super().action(job, action, token, fence, **fields)
                if action == 'begin':
                    self.control.cancel(job)
                return result
        result, _, _ = self.execute(CancelAfterBegin(self.control))
        self.assertEqual(result['status'], 'error')
        self.assertIsNone(result['result'])
        self.assertEqual(self.control.power_demand()['stop_blockers'], 0)

    def test_exact_proven_presend_not_inferred_from_missing_observation(self):
        """Only native validated before-send evidence resolves the exact original journal operation."""
        stamp = time.time()
        event = dict(stage='provider_transport', seconds=.1, ok=False, label=json.dumps(dict(
            logical_id='d'*32, provider='cloudru', ordinal=1, phase='tcp_connect', outcome='error',
            exception_type='ConnectTimeout', observed_at=stamp, elapsed_seconds=.1,
            endpoint_send_started=False, proven_presend=True, attempt_started_at=stamp-.1)))
        self.catalogue.card_operation(self.identity.key, 'shop.test', self.url, operation_id=self.operation,
                                     resolve=True, evidence={'basis': 'proven_presend', 'events': [event]})
        self.assertEqual(read_catalogue(self.catalogue.path, self.selection)['outcome'], 'proven_presend')
        other = dict(self.selection, operation_id='e'*32)
        self.assertEqual(read_catalogue(self.catalogue.path, other)['outcome'], 'journal_mismatch')

    def test_unrelated_same_card_head_is_not_this_operation(self):
        """A different observation at the same URL cannot settle this pending ordinary reservation."""
        original = self.operation
        self.operation = 'd'*32
        self.publish()
        self.operation = original
        self.assertEqual(read_catalogue(self.catalogue.path, self.selection)['outcome'], 'no_observation')

    def test_closed_terminal_and_checkpoint_boundaries(self):
        """The dedicated kind rejects premature results, raw extra fields, and foreign operation IDs."""
        claim, _ = self.queue_claim()
        job, token, fence = claim['job_id'], claim['lease_token'], claim['fence']
        self.control.begin(job, token, fence)
        result = dict(origin_job_id=self.origin, operation_id=self.operation,
                      outcome='no_observation', observation_id=None)
        snapshot = dict(job_id=job, command=KIND, status='done', result=result)
        with self.assertRaises(DispatchError):
            self.control.checkpoint(job, token, fence, 1, snapshot)
        with self.assertRaises(DispatchError):
            self.control.complete(job, token, fence, [], dict(snapshot, raw='must not persist'), 'done')
        bad = dict(snapshot, result=dict(result, operation_id='d'*32))
        with self.assertRaises(ProtocolError):
            self.control.complete(job, token, fence, [], bad, 'done')
        self.assertIsNone(self.control.public(job).get('result'))

    def test_unsafe_url_selector_excluded(self):
        """A redacted original URL cannot be guessed or queued from only its host/hash."""
        with self.control.tx() as db:
            row = db.execute('SELECT snapshot FROM dispatch WHERE id=?', (self.origin,)).fetchone()
            snapshot = json.loads(row['snapshot'])
            snapshot[ORDINARY_CARD_CHECKPOINTS][0]['url'] = None
            db.execute('UPDATE dispatch SET snapshot=? WHERE id=?', (json.dumps(snapshot), self.origin))
        self.assertEqual(cards(self.control, self.origin, ACTOR)['cards'], [])
        with self.assertRaises(DispatchError):
            cards(self.control, self.origin, ACTOR, self.operation, enqueue=True)

    def test_wal_missing_sidecars_refused_before_connect(self):
        """A WAL main file without shared files never creates them as an accidental read side effect."""
        path = self.root/'unshared.sqlite3'
        with closing(sqlite3.connect(path)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE fixture(id)')
        self.assertFalse(Path(str(path)+'-wal').exists())
        self.assertFalse(Path(str(path)+'-shm').exists())
        with self.assertRaises(OSError):
            read_catalogue(path, self.selection)
        self.assertFalse(Path(str(path)+'-wal').exists())
        self.assertFalse(Path(str(path)+'-shm').exists())

    def test_symlink_catalogue_refused(self):
        """The evidence reader cannot follow a substituted main file outside its approved path."""
        link = self.root/'link.sqlite3'
        link.symlink_to(self.catalogue.path)
        with self.assertRaises(ValueError):
            read_catalogue(link, self.selection)

    def test_late_cancel_strips_result_in_terminal_transaction(self):
        """Cancellation after the final heartbeat exposes no read result even through generic GET."""
        class CancelBeforeComplete(DirectControl):
            """Race a normal cancellation immediately before the genuine complete transaction."""
            def action(self, job, action, token, fence, **fields):
                """Preserve all native RPCs while placing cancel at the exact late boundary."""
                if action == 'complete':
                    self.control.cancel(job)
                return super().action(job, action, token, fence, **fields)
        result, _, claim = self.execute(CancelBeforeComplete(self.control))
        self.assertEqual(result['status'], 'error')
        direct = self.control.public(claim['job_id'])
        self.assertEqual(direct['status'], 'cancelled')
        self.assertNotIn('result', direct)
        with self.control.tx() as db:
            stored = json.loads(db.execute('SELECT snapshot FROM dispatch WHERE id=?', (claim['job_id'],)).fetchone()[0])
        self.assertEqual(stored['status'], 'cancelled')
        self.assertNotIn('result', stored)

    def test_original_integer_position_number_is_preserved(self):
        """Original integer row labels, including zero, are not silently narrowed by the action."""
        self.assertEqual(validate_selection(dict(self.selection, position_number=0))['position_number'], 0)
        with self.assertRaises(ProtocolError):
            validate_selection(dict(self.selection, position_number=True))


class ReconciliationAPITests(unittest.TestCase):
    """The actual authenticated ASGI read entry never initializes CONTROL storage."""

    def setUp(self):
        """Reuse constructor-only server config and real auth from existing native fixtures."""
        from .test_runner_dispatch378 import RemoteAPI378Tests
        self.fixture = RemoteAPI378Tests('test_actual_asgi_enqueue_status_offline_and_all_native_authority_denied')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_get_missing_store_is_closed_without_creation(self):
        """Authenticated list/status GET cannot mkdir, initialize SQLite or manufacture a job."""
        from .test_runner_dispatch378 import native, HUMAN
        path = self.fixture.root/'never-created'
        with patch.object(native, 'OUTPUT_DIR', path), patch.object(native, '_runner_store', side_effect=AssertionError('constructor on GET')):
            for route in ('/research/aaaaaaaaaaaa/pending-cards',
                          '/research/aaaaaaaaaaaa/pending-cards/'+'c'*32+'/reconcile'):
                response = self.fixture.client.get(route, headers=HUMAN)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()['detail'], 'ordinary_card_evidence_unavailable')
        self.assertFalse(path.exists())

    def test_get_existing_store_uses_read_path_not_constructor(self):
        """Both exact owned read endpoints work with constructor denied and preserve saved bytes."""
        import shutil
        from .test_runner_dispatch378 import native, HUMAN
        source = ReconciliationTests('test_get_owner_and_no_queue')
        source.setUp()
        self.addCleanup(source.doCleanups)
        root = self.fixture.root.resolve()
        target = root/'runner_control'
        shutil.copytree(source.control.root, target)
        with sqlite3.connect(target/'dispatch.sqlite3') as db:
            db.execute('UPDATE dispatch SET actor=? WHERE id=?', ('server-basic:ivan', source.origin))
        before = (target/'dispatch.sqlite3').read_bytes()
        with patch.object(native, 'OUTPUT_DIR', root), patch.object(native, '_runner_store', side_effect=AssertionError('constructor on GET')):
            first = self.fixture.client.get('/research/'+source.origin+'/pending-cards', headers=HUMAN)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json()['cards'][0]['status'], 'not_requested')
            second = self.fixture.client.get('/research/'+source.origin+'/pending-cards/'+source.operation+'/reconcile', headers=HUMAN)
            self.assertEqual(second.status_code, 200, second.text)
            self.assertEqual(second.json()['status'], 'not_requested')
        self.assertEqual((target/'dispatch.sqlite3').read_bytes(), before)
