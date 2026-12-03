"""Offline native diagnostic lifecycle and private CONTROL ingress contracts."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from .browser_network_diagnostic import NetworkDiagnostic, validate_diagnostic
from .browser_netlog_summary import receipt
from .runner_protocol import CATALOGUE_PRICE_REFRESH, ProtocolError, command
from .runner_control import DispatchError
from . import test_runner_price_target as targets


def diagnostic_value(job='a' * 12, operation='b' * 32):
    """Return a safe unknown fixture receipt without URLs, headers, or raw exception text."""
    return dict(receipt('failed', 10, reason='invalid_trace'), job_id=job, operation_id=operation,
                storage_state_loaded=True, phase='navigation_returned', availability='observed')


class DiagnosticLifecycleTests(unittest.TestCase):
    """Exercise bounded raw trace handling without launching Chromium or using network."""

    def test_strict_shape_and_cross_fields(self):
        """Unknown/raw fields, invalid types, and positive pre-navigation claims are refused."""
        good = diagnostic_value()
        self.assertEqual(validate_diagnostic(good), good)
        for change in ({'url': 'PRIVATE'}, {'storage_state_loaded': 1}, {'elapsed_ms': 30001},
                       {'job_id': 'wrong'}, {'phase': 'context_ready', 'stage': 'headers',
                                            'state': 'completed', 'route': 'direct'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_diagnostic(dict(good, **change))

    def test_cutoff_freezes_before_cleanup(self):
        """Time after goto cannot expand the accepted interval, even on repeated cleanup."""
        observer = NetworkDiagnostic()
        with patch('engine.browser_network_diagnostic.time.monotonic', side_effect=[100., 104.]):
            observer.begin('https://example.test/card', 3000, compatible=True)
            observer.freeze('timeout')
        self.assertEqual((observer.started, observer.cutoff), (100000, 103000))

    def test_invalid_or_unclosed_trace_is_unknown_and_removed(self):
        """Malformed/unflushed data never becomes a network conclusion and leaves no file."""
        for confirmed in (True, False):
            with self.subTest(confirmed=confirmed), tempfile.TemporaryDirectory() as root:
                observer = NetworkDiagnostic()
                observer.directory = Path(root) / 'private'
                observer.directory.mkdir(mode=0o700)
                observer.path = observer.directory / 'trace.json'
                observer.path.write_bytes(b'PRIVATE not JSON')
                observer.begin('https://example.test/card', 1000, compatible=True)
                observer.freeze('failed')
                observer.finish(shutdown_confirmed=confirmed)
                result = observer.result('a' * 12, 'b' * 32)
                self.assertEqual(result['reason'], 'invalid_trace')
                self.assertNotIn('PRIVATE', json.dumps(result))
                self.assertFalse(observer.directory.exists())
                self.assertEqual(result['availability'], 'unavailable')

    def test_overcap_trace_unavailable(self):
        """The raw byte limit is checked before reading or classifying trace contents."""
        with tempfile.TemporaryDirectory() as root:
            observer = NetworkDiagnostic()
            observer.directory = Path(root) / 'private'
            observer.directory.mkdir()
            observer.path = observer.directory / 'trace.json'
            with observer.path.open('wb') as stream:
                stream.truncate(8 * 1024 * 1024 + 1)
            observer.context_ready(True)
            observer.begin('https://example.test/card', 1000, compatible=True)
            observer.freeze('timeout')
            observer.finish(shutdown_confirmed=True)
            self.assertEqual(observer.result('a' * 12, 'b' * 32)['availability'], 'unavailable')
            self.assertFalse(observer.directory.exists())

    def test_incompatible_context_does_not_claim_loaded_state(self):
        """A different persistent context cannot borrow the initial context's state claim."""
        observer = NetworkDiagnostic()
        observer.context_ready(True)
        observer.begin('https://example.test/card', 1000, compatible=False)
        observer.freeze('failed')
        observer.finish(shutdown_confirmed=True)
        result = observer.result('a' * 12, 'b' * 32)
        self.assertEqual((result['availability'], result['storage_state_loaded']), ('unavailable', False))

    def test_multiple_navigation_unavailable(self):
        """A second goto cannot be attributed to the requested one-card observer."""
        observer = NetworkDiagnostic()
        for _ in range(2):
            observer.begin('https://example.test/card', 1000, compatible=True)
            observer.freeze('committed')
        observer.finish(shutdown_confirmed=True)
        self.assertEqual(observer.result('a' * 12, 'b' * 32)['availability'], 'unavailable')

    def test_cleanup_failure_is_explicit_without_raising(self):
        """Cleanup diagnostics cannot replace an ordinary capture error or assert success."""
        observer = NetworkDiagnostic()
        observer.directory = Path('/not-used')
        with patch('engine.browser_network_diagnostic.shutil.rmtree', side_effect=OSError('PRIVATE')):
            observer.finish(shutdown_confirmed=False)
        self.assertEqual(observer.result('a' * 12, 'b' * 32)['availability'], 'cleanup_unconfirmed')

    def test_only_pinned_true_command(self):
        """Legacy command remains exact; diagnostics cannot be unpinned or public research input."""
        base = dict(version=1, kind=CATALOGUE_PRICE_REFRESH)
        target = dict(product_id='a' * 64, starting_observation_id='b' * 32)
        self.assertEqual(command(dict(base, payload={})), dict(base, payload={}))
        command(dict(base, payload=dict(canary=True, target=target, network_diagnostic=True)))
        for payload in ({'canary': True, 'network_diagnostic': True},
                        {'canary': True, 'target': target, 'network_diagnostic': False}):
            with self.assertRaises(ProtocolError):
                command(dict(base, payload=payload))


class DiagnosticControlTests(targets.PinnedPriceRefreshTests):
    """Use actual native dispatch/publish and cold CONTROL readers in disposable stores."""

    def test_native_terminal_diagnostic_roundtrip(self):
        """A nominated opt-in job retains only its exact safe terminal diagnostic."""
        _, head = self.add_canary_second_head()
        target = self.target(head)
        job = self.control.enqueue_price_refresh(targets.fixtures.KEY, work_seconds=180,
                                                canary=True, target=target, network_diagnostic=True)
        self.service.boot()

        def capture(browser, position, url, **fields):
            """Use native fixture capture and a synthetic unavailable observer, with no wire."""
            self.assertIsNotNone(browser.network_diagnostic)
            return self.capture_canary_card(browser, position, url, **fields)

        self.run_refresh(capture=capture)
        result = self.cold_control().public(job)
        self.assertEqual(result['network_diagnostic']['job_id'], job)
        self.assertEqual(result['network_diagnostic']['operation_id'], result['canary']['operation_id'])
        self.assertEqual(result['network_diagnostic']['availability'], 'unavailable')

    def test_opted_in_cas_skip_remains_done_without_wire_or_diagnostic(self):
        """The native pinned CAS refusal keeps its original done/skip outcome under opt-in."""
        jobs = []

        def enqueue(target):
            """Opt the existing native race scenario into its exact private diagnostic command."""
            job = self.control.enqueue_price_refresh(targets.fixtures.KEY, work_seconds=180,
                                                     canary=True, target=target, network_diagnostic=True)
            jobs.append(job)
            return job

        with patch.object(self, 'enqueue_target', side_effect=enqueue):
            self.test_pinned_read_to_reserve_race_refuses_without_attempt()
        result = self.cold_control().public(jobs[0])
        self.assertEqual((result['dispatch_state'], result['canary']['state']), ('done', 'skipped'))
        self.assertNotIn('network_diagnostic', result)
        self.assertEqual(self.capture_calls, [])

    def test_opted_in_prior_pending_stays_skip(self):
        """An existing ordinary card operation remains unknown without wire or diagnostic."""
        import uuid
        first, _ = self.add_canary_second_head()
        product = self.cold_catalogue()['product_id']
        self.catalogue.store.card_operation(product, first['host'], first['url'], operation_id=uuid.uuid4().hex)
        before = self.cold_catalogue()
        job = self.control.enqueue_price_refresh(targets.fixtures.KEY, work_seconds=180,
                                                canary=True, target=self.target(first), network_diagnostic=True)
        self.service.boot()
        self.run_refresh()
        result = self.cold_control().public(job)
        self.assertEqual((result['dispatch_state'], result['canary']['outcome']),
                         ('done', 'refresh_prior_operation_unknown'))
        self.assertNotIn('network_diagnostic', result)
        self.assertEqual(self.capture_calls, [])
        self.assertEqual(self.cold_catalogue(), before)

    def test_checkpoint_diagnostic_refused_before_persistence(self):
        """Even a valid summary is refused on the nonterminal snapshot lane."""
        with self.assertRaises(DispatchError):
            self.control.checkpoint('a' * 12, 'irrelevant', 1, 1,
                                    dict(job_id='a' * 12, network_diagnostic=diagnostic_value()))

    def test_approval_recovery_cannot_smuggle_diagnostic(self):
        """The unrelated approval recovery lane rejects the reserved field before any write."""
        for snapshot in (dict(status='done', network_diagnostic={'raw': 'PRIVATE'}),
                         dict(status='done', canary={'network_diagnostic': {'raw': 'PRIVATE'}})):
            with self.subTest(snapshot=snapshot), self.assertRaises(DispatchError):
                self.control.approval_recovery_complete('a' * 12, 'unused', snapshot, 'b' * 64)

    def test_terminal_binding_rejects_job_operation_raw_and_uncertain(self):
        """The real complete lane rejects foreign/raw or nonterminal diagnostics without persistence."""
        _, head = self.add_canary_second_head()
        target = self.target(head)
        job = self.control.enqueue_price_refresh(targets.fixtures.KEY, work_seconds=180,
                                                canary=True, target=target, network_diagnostic=True)
        self.service.boot()
        claim = self.control.claim('test-network-diagnostic', self.control.seal)
        token, fence = claim['lease_token'], claim['fence']
        self.control.begin(job, token, fence)
        operation = 'b' * 32
        nomination = dict(target, operation_id=operation, target=target, state='nominated')
        self.control.checkpoint(job, token, fence, 1, dict(job_id=job, canary=nomination))
        card = dict(nomination, state='settled', admitted=True)
        good = dict(job_id=job, status='done', canary=card,
                    network_diagnostic=diagnostic_value(job, operation))
        for change, outcome in (({'job_id': 'c' * 12}, 'done'),
                                ({'operation_id': 'd' * 32}, 'done'),
                                ({'raw': 'PRIVATE'}, 'done'), ({}, 'uncertain')):
            snapshot = dict(good, network_diagnostic=dict(good['network_diagnostic'], **change))
            with self.subTest(change=change, outcome=outcome), self.assertRaises(DispatchError):
                self.control.complete(job, token, fence, [], snapshot, outcome)
        self.assertNotIn('network_diagnostic', self.cold_control().public(job))
        self.control.complete(job, token, fence, [], good, 'done')
        self.assertEqual(self.cold_control().public(job)['network_diagnostic'], good['network_diagnostic'])

    def test_unopted_command_cannot_publish_summary(self):
        """Even a valid nomination cannot authorize diagnostics absent immutable opt-in."""
        _, head = self.add_canary_second_head()
        target = self.target(head)
        job = self.enqueue_target(target)
        self.service.boot()
        claim = self.control.claim('test-unopted-diagnostic', self.control.seal)
        token, fence = claim['lease_token'], claim['fence']
        self.control.begin(job, token, fence)
        operation = 'b' * 32
        card = dict(target, target=target, operation_id=operation, state='settled', admitted=True)
        self.control.checkpoint(job, token, fence, 1, dict(job_id=job, canary=dict(card, state='nominated')))
        with self.assertRaises(DispatchError):
            self.control.complete(job, token, fence, [], dict(job_id=job, status='done', canary=card,
                                  network_diagnostic=diagnostic_value(job, operation)), 'done')


class SourceClosureTests(unittest.TestCase):
    """Keep old attestations readable but require both observer modules for new authorization."""

    def test_current_and_previous_source_shapes(self):
        """Old shape validation is not permission to create a new incomplete current seal."""
        from .search import acquisition_source_intent as intent
        current = intent.components(Path(__file__).parent)
        seal = intent.attest({}, current)
        self.assertEqual(intent.validate(seal), seal)
        old = {name: current[name] for name in intent.PRE_NETWORK_DIAGNOSTIC_SOURCE_FILES}
        historical = dict(seal, components=old)
        historical['sha256'] = intent.digest({key: value for key, value in historical.items() if key != 'sha256'})
        self.assertEqual(intent.validate(historical), historical)
        with self.assertRaises(intent.IntentInvalid):
            intent.attest({}, old)
        for name in ('browser_network_diagnostic.py', 'browser_netlog_summary.py'):
            self.assertIn(name, current)
            self.assertIn('!public/engine/' + name, (Path(__file__).parents[1] / 'deploy/.dockerignore').read_text())
