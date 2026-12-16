"""Frozen old known_cards row -> unchanged exact read command; no capture or wire."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest

from .ordinary_card_reconciliation import cards
from .runner_control import RunnerControl, DispatchError
from .runner_protocol import digest
from .search.catalogue import CatalogueStore, ProductIdentity
from . import test_ordinary_card_reconciliation as ordinary_fixtures

ACTOR = ordinary_fixtures.ACTOR


class KnownCardReconciliationTests(unittest.TestCase):
    """Exercise real CONTROL and native SQLite using the old row55 projection layout."""

    clock = ordinary_fixtures.ReconciliationTests.clock
    publish = ordinary_fixtures.ReconciliationTests.publish
    queue_claim = ordinary_fixtures.ReconciliationTests.queue_claim
    execute = ordinary_fixtures.ReconciliationTests.execute

    def setUp(self):
        """Enqueue a genuine known-card command and serialize its original owned native journal."""
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.now = [time.time()]
        self.control = RunnerControl(self.root/'control', 'a'*64, clock=self.clock)
        self.url = 'https://shop.test/card'
        self.position = dict(number=55, name='Cable fixture', type_mark='ABC123', qty=1, unit='м', is_unique=False,
            source_evidence=dict(reader='native_pdf', cells=dict(name='Cable fixture', model='', article='ABC123', maker='Maker')))
        self.request = dict(version=1, kind='known_cards', payload=dict(positions=[self.position],
                            targets=[dict(index=0, url=self.url)], extract=False))
        self.origin = self.control.enqueue(self.request, 'known-card-request-fixture', ACTOR)
        with self.control.tx() as db:
            db.execute("UPDATE lifecycle SET phase='RUNNING'")
        self.claim = self.control.claim('fixture-runner', self.control.seal)
        self.control.begin(self.origin, self.claim['lease_token'], self.claim['fence'])
        self.catalogue = CatalogueStore(self.root/'catalogue.sqlite3')
        self.identity = ProductIdentity('article', 'ABC123', 'Maker')
        self.admission = self.catalogue.acquire_unknown(self.identity, ['shop.test'], owner=self.origin)
        self.operation = 'c'*32
        self.catalogue.card_operation(self.identity.key, 'shop.test', self.url, operation_id=self.operation,
            acquisition=self.admission, evidence=dict(job_id=self.origin, generation=self.admission.generation))
        self.catalogue.finish_acquisition(self.admission, error='card_operation_unknown')
        product = self.catalogue.lookup(self.identity)
        self.snapshot = dict(job_id=self.origin, status='done', command='known_cards',
            rows=[dict(index=0, number=55, catalogue_product_id=product['product_id'],
                       catalogue_acquisition=product['acquisition'], catalogue_refresh_attempts=product['refresh_attempts'],
                       known_card_result=dict(url=self.url, status='unknown', reason_code='card_operation_unknown',
                                              observation_id=None, quote_qualified=False))])
        self.control.complete(self.origin, self.claim['lease_token'], self.claim['fence'], [], self.snapshot, 'done')

    def save_snapshot(self):
        """Persist an explicitly modified synthetic historical row for a negative contract fixture."""
        with self.control.tx() as db:
            db.execute('UPDATE dispatch SET snapshot=? WHERE id=?', (json.dumps(self.snapshot), self.origin))

    def listing(self):
        """Read the original actor-owned list through the same API core used for ordinary cards."""
        return cards(self.control, self.origin, ACTOR)['cards']

    def test_old_shape_exposes_exact_native_operation_and_reuses_worker(self):
        """Unique original journal authority creates v1 selection, cold read and one same-key result."""
        view = self.listing()
        self.assertEqual(len(view), 1)
        self.assertEqual((view[0]['operation_id'], view[0]['position_number']), (self.operation, 55))
        self.assertEqual(view[0]['status'], 'not_requested')
        before = self.catalogue.path.read_bytes()
        result, _, _ = self.execute()
        self.assertEqual(result['result']['outcome'], 'no_observation')
        self.assertEqual(self.catalogue.path.read_bytes(), before)
        self.assertEqual(cards(self.control, self.origin, ACTOR, self.operation, enqueue=True), result)
        self.assertEqual(self.control.power_demand()['queued'], 0)

    def test_owner_and_missing_saved_fields_cannot_fall_back_to_native_scan(self):
        """A real existing native pending op supplies no selector when the original saved row lacks authority."""
        with self.assertRaises(DispatchError):
            cards(self.control, self.origin, 'server-basic:other')
        original = copy.deepcopy(self.snapshot)
        for field in ('catalogue_acquisition', 'catalogue_refresh_attempts', 'catalogue_product_id'):
            self.snapshot = copy.deepcopy(original)
            del self.snapshot['rows'][0][field]
            self.save_snapshot()
            self.assertEqual(self.listing(), [], field)

    def test_foreign_generation_or_product_is_not_selected(self):
        """Owner/generation/product mismatch never aliases another URL's pending native work."""
        original = copy.deepcopy(self.snapshot)
        changes = [('owner', 'e'*12), ('generation', 999), ('product', 'd'*64)]
        for field, value in changes:
            self.snapshot = copy.deepcopy(original)
            row = self.snapshot['rows'][0]
            if field == 'product':
                row['catalogue_product_id'] = value
            else:
                evidence = row['catalogue_refresh_attempts'][0]['card_operation']['evidence']
                evidence['job_id' if field == 'owner' else field] = value
            self.save_snapshot()
            self.assertEqual(self.listing(), [], field)

    def test_ambiguous_saved_pending_ids_do_not_select_latest(self):
        """Two original owned pending operations cannot be reduced by time, order or filename."""
        attempts = self.snapshot['rows'][0]['catalogue_refresh_attempts']
        second = copy.deepcopy(attempts[0])
        second['catalogue_attempt_id'] += 1
        second['catalogue_attempt_revision'] += 1
        second['card_operation']['operation_id'] = 'd'*32
        attempts.append(second)
        self.save_snapshot()
        self.assertEqual(self.listing(), [])

    def test_resolved_or_duplicate_saved_journal_is_not_pending(self):
        """A resolved event or duplicate native append ID cannot authorize this pending-only adapter."""
        original = copy.deepcopy(self.snapshot)
        attempts = self.snapshot['rows'][0]['catalogue_refresh_attempts']
        second = copy.deepcopy(attempts[0])
        second['catalogue_attempt_id'] += 1
        second['catalogue_attempt_revision'] += 1
        second['card_operation'].update(state='resolved', evidence={'basis': 'observation'})
        attempts.append(second)
        self.save_snapshot()
        self.assertEqual(self.listing(), [])
        self.snapshot = original
        attempts = self.snapshot['rows'][0]['catalogue_refresh_attempts']
        attempts.append(copy.deepcopy(attempts[0]))
        self.save_snapshot()
        self.assertEqual(self.listing(), [])

    def test_target_number_and_original_result_are_required(self):
        """Wrong target/row label, already observed result or refused source does not expose an action."""
        original = copy.deepcopy(self.snapshot)
        for field, value in [('number', 56), ('url', 'https://shop.test/other'), ('status', 'observed'),
                             ('reason_code', 'invented_unknown'), ('quote_qualified', True)]:
            self.snapshot = copy.deepcopy(original)
            row = self.snapshot['rows'][0]
            if field == 'number':
                row[field] = value
            else:
                row['known_card_result'][field] = value
            self.save_snapshot()
            self.assertEqual(self.listing(), [], field)

    def test_non_done_known_dispatch_exposes_no_action(self):
        """Only the terminal done old layout is supported; uncertainty cannot mint more authority."""
        with self.control.tx() as db:
            db.execute("UPDATE dispatch SET state='uncertain' WHERE id=?", (self.origin,))
        self.assertEqual(self.listing(), [])

    def test_original_request_digest_and_identity_ambiguity_refuse(self):
        """The known-only adapter verifies original immutable command identity and unambiguous product."""
        with self.control.tx() as db:
            db.execute('UPDATE dispatch SET request_sha=? WHERE id=?', ('e'*64, self.origin))
        self.assertEqual(self.listing(), [])
        with self.control.tx() as db:
            db.execute('UPDATE dispatch SET request_sha=? WHERE id=?', (digest(self.request), self.origin))
        self.snapshot['rows'][0]['catalogue_identity_ambiguous'] = True
        self.save_snapshot()
        self.assertEqual(self.listing(), [])

    def test_malformed_snapshot_and_boolean_generation_refuse(self):
        """A list snapshot or Python bool cannot masquerade as the original typed generation."""
        original = copy.deepcopy(self.snapshot)
        self.snapshot = []
        self.save_snapshot()
        self.assertEqual(self.listing(), [])
        self.snapshot = original
        self.snapshot['rows'][0]['catalogue_refresh_attempts'][0]['card_operation']['evidence']['generation'] = True
        self.save_snapshot()
        self.assertEqual(self.listing(), [])

    def test_resolved_operation_cannot_be_resurrected(self):
        """An append after resolution cannot reopen the same native operation ID."""
        attempts = self.snapshot['rows'][0]['catalogue_refresh_attempts']
        resolved = copy.deepcopy(attempts[0])
        resolved['catalogue_attempt_id'] += 1
        resolved['catalogue_attempt_revision'] += 1
        resolved['card_operation'].update(state='resolved', evidence={'basis':'observation'})
        reopened = copy.deepcopy(attempts[0])
        reopened['catalogue_attempt_id'] += 2
        reopened['catalogue_attempt_revision'] += 2
        attempts.extend([resolved, reopened])
        self.save_snapshot()
        self.assertEqual(self.listing(), [])

    def test_two_targets_cannot_share_action_operation_id(self):
        """The operation-addressed endpoint cannot ambiguously choose the first of two saved rows."""
        second_position = dict(self.position, number=56)
        second_url = 'https://shop.test/other'
        self.request['payload']['positions'].append(second_position)
        self.request['payload']['targets'].append(dict(index=1, url=second_url))
        second_row = copy.deepcopy(self.snapshot['rows'][0])
        second_row.update(index=1, number=56)
        second_row['known_card_result']['url'] = second_url
        second_row['catalogue_refresh_attempts'][0]['url'] = second_url
        self.snapshot['rows'].append(second_row)
        with self.control.tx() as db:
            db.execute('UPDATE dispatch SET input=?,request_sha=? WHERE id=?',
                       (json.dumps(self.request), digest(self.request), self.origin))
        self.save_snapshot()
        self.assertEqual(self.listing(), [])
