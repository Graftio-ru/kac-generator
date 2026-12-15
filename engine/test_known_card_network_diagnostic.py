"""Offline stock known-card NetLog publication across a stopped CONTROL reopen."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from . import app, known_card_runner
from .browser_netlog_summary import receipt
from .runner_control import DispatchError, RunnerControl
from .runner_executor import DirectControl, NativeResearchRunner
from .schemas import PositionIn
from .search.catalogue import CatalogueStore, identity_for_position

URL = 'https://supplier.example/item'
HOST = 'supplier.example'
SEAL = 'a' * 64
VM = 'fixture-vm'


def netlog(scenario, start, cutoff, url):
    """Emit one unique browser request and synthetic pre-cutoff transport evidence."""
    records = []

    def event(name, phase, tick, **params):
        """Add a single exact request-source event with its original receipt clock."""
        records.append((name, phase, tick, params))

    event('URL_REQUEST_START_JOB', 1, start + 1, url=url, method='GET')
    event('HTTP_STREAM_JOB_CONTROLLER_PROXY_SERVER_RESOLVED', 0, start + 2,
          proxy_chain='[http://private-proxy:80]' if scenario == 'proxy' else '[direct://]')
    if scenario == 'headers':
        event('HTTP_TRANSACTION_READ_RESPONSE_HEADERS', 0, start + 8, headers=['PRIVATE'])
    elif scenario == 'waiting_headers':
        event('HTTP_TRANSACTION_SEND_REQUEST', 1, start + 3)
        event('HTTP_TRANSACTION_SEND_REQUEST', 2, start + 4)
        event('HTTP_TRANSACTION_READ_HEADERS', 1, start + 5)
    elif scenario in {'dns', 'tcp', 'tls'}:
        phase, error = {'dns': ('HOST_RESOLVER_MANAGER_REQUEST', -105),
                        'tcp': ('TCP_CONNECT', -102), 'tls': ('SSL_CONNECT', -107)}[scenario]
        event(phase, 1, start + 3)
        event(phase, 2, start + 4, net_error=error)
    elif scenario == 'ambiguous':
        event('URL_REQUEST_START_JOB', 1, start + 3, url=url, method='GET')
    # A late cancellation and headers after cleanup cannot classify the navigation.
    event('URL_REQUEST', 2, cutoff + 1, net_error=-3)
    event('HTTP_TRANSACTION_READ_RESPONSE_HEADERS', 0, cutoff + 2, headers=['PRIVATE'])
    event_ids = {name: index for index, name in enumerate(dict.fromkeys(r[0] for r in records))}
    return json.dumps(dict(
        constants=dict(logEventTypes=event_ids,
                       logEventPhase={'PHASE_BEGIN': 1, 'PHASE_END': 2, 'PHASE_NONE': 0}),
        events=[dict(type=event_ids[name], phase=phase, time=str(tick), source={'id': 1}, params=params)
                for name, phase, tick, params in records])).encode()


class LostTerminalAck(DirectControl):
    """Simulate a lost reply after CONTROL has durably saved the diagnostic."""

    def __init__(self, control):
        """Count terminal RPCs independently of the already committed result."""
        super().__init__(control)
        self.completions = 0

    def action(self, job, action, token, fence, **fields):
        """Drop only the terminal reply, after applying the real CONTROL action."""
        result = super().action(job, action, token, fence, **fields)
        if action == 'complete':
            self.completions += 1
            raise TimeoutError('fixture lost terminal acknowledgement')
        return result


class TraceBrowser:
    """Stand in for Chromium while exercising the real observer finish and decoder."""

    def __init__(self, root, scenario):
        """Keep one private trace file inside the isolated test root."""
        self.root, self.scenario = root, scenario
        self.network_diagnostic = None
        self.navigations = 0

    def __enter__(self):
        """Use the same browser object after the native command attaches its observer."""
        return self

    def goto(self, url):
        """Simulate one browser deadline after Chromium produced transport events."""
        self.navigations += 1
        observer = self.network_diagnostic
        actual = url + '/different' if self.scenario == 'wrong_url' else url
        if observer is not None:
            observer.directory = self.root / 'private'
            observer.directory.mkdir()
            observer.path = observer.directory / 'trace.json'
            observer.context_ready(loaded=True)
            observer.begin(actual, 10000, compatible=True)
            # Model the deadline with the observer's own cutoff logic and clock.
            with patch('engine.browser_network_diagnostic.time.monotonic',
                       return_value=(observer.cutoff + 1) / 1000):
                observer.freeze('timeout')
            observer.path.write_bytes(
                b'{}' if self.scenario == 'incomplete'
                else netlog(self.scenario, observer.started, observer.cutoff, actual))
        else:
            # The same events exist at the transport boundary even without observer wiring.
            netlog(self.scenario, 10000, 20000, actual)
        raise TimeoutError('PRIVATE fixture timeout')

    def __exit__(self, *_error):
        """Flush/reduce only at browser exit, as the real Browser does."""
        if self.network_diagnostic is not None:
            self.network_diagnostic.finish(shutdown_confirmed=True)


class KnownCardNetLogTests(unittest.TestCase):
    """Drive the public request, actual native fence and cold authentic result."""

    def run_job(self, root, scenario, *, opt_in=None, method='browser', lost_ack=False):
        """Contain a single native card and stop before reopening the control store."""
        root = Path(root)
        browser = TraceBrowser(root, scenario)
        position = PositionIn(number=55, name='Угол DKC', type_mark='36785KZL', unit='компл.', qty=2,
                              source_evidence={'reader': 'native_pdf', 'cells': dict(
                                  name='Угол DKC', article='36785KZL', maker='DKC', model='')})
        identity = identity_for_position(position)
        store = CatalogueStore(root / 'catalogue.sqlite3')
        seed = store.acquire_unknown(identity, [HOST], owner='seed')
        self.assertTrue(store.finish_acquisition(seed))
        control = RunnerControl(root / 'control', SEAL, lease_seconds=1800)
        with control.lifecycle_fence(VM, 'start', 'fixture-start') as lifecycle:
            lifecycle.publish_intent('fixture-start')
            control.reconcile_lifecycle(lifecycle, 'running')
        body = dict(positions=[position.model_dump(mode='json')],
                    targets=[{'index': 0, 'url': URL}], extract=False)
        if opt_in is not None:
            body['network_diagnostic'] = opt_in

        def capture(_store, _identity, _position, url, *, browser, **_fields):
            """Replace supplier I/O only; the native reservation happens beforehand."""
            return browser.goto(url)

        with (patch.object(app, '_remote_control', return_value=True),
              patch.object(app, '_runner_store', return_value=control),
              patch('engine.server_auth.approval_actor', return_value='server-basic:fixture'),
              patch.object(app, 'RESEARCH_JOB_DIR', root / 'native'),
              patch.object(app, '_catalogue_store', return_value=store),
              patch.object(app, '_browser_factory', return_value=browser),
              patch('engine.search.whitelist.whitelist_hosts', return_value=[HOST]),
              patch('engine.search.whitelist.fallback_hosts', return_value=[]),
              patch.object(known_card_runner, 'selected', return_value={'host': HOST, 'method': method}),
              patch.object(known_card_runner, 'capture_and_publish', side_effect=capture),
              TestClient(app.app) as client):
            response = client.post('/research/cards', json=body,
                                   headers={'Idempotency-Key': 'known-card-netlog-12345'})
            if opt_in is False:
                self.assertEqual(response.status_code, 422)
                self.assertEqual(browser.navigations, 0)
                return None, None
            self.assertEqual(response.status_code, 200, response.text)
            job = response.json()['job_id']
            claim = control.claim('fixture-runner', SEAL)
            self.assertEqual(claim['request']['payload'], body)
            try:
                transport = LostTerminalAck(control) if lost_ack else DirectControl(control)
                runner = NativeResearchRunner(root / 'runner', transport, app, heartbeat_seconds=1000)
                if lost_ack:
                    with self.assertRaisesRegex(TimeoutError, 'lost terminal acknowledgement'):
                        runner.execute(claim, SEAL)
                    self.assertEqual(transport.completions, 1)
                else:
                    self.assertEqual(runner.execute(claim, SEAL)['state'], 'done')
            finally:
                app._research_store().close()
        self.assertEqual(browser.navigations, int(method == 'browser'))
        self.assertFalse((root / 'private').exists())
        with control.lifecycle_fence(VM, 'stop', 'fixture-stop') as lifecycle:
            lifecycle.publish_intent('fixture-stop')
            control.reconcile_lifecycle(lifecycle, 'stopped')
        cold = RunnerControl(root / 'control', SEAL)
        with patch.object(app, '_runner_store', return_value=cold), patch.object(app, '_remote_control', return_value=True), TestClient(app.app) as client:
            response = client.get('/research/' + job)
            self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result['downloads'], [])
        self.assertFalse(result['business_complete'])
        operations = [attempt['card_operation'] for attempt in store.lookup(identity)['refresh_attempts']
                      if 'card_operation' in attempt]
        if method != 'browser':
            self.assertEqual(operations, [])
            return result, None
        operation, = operations
        self.assertEqual(operation['state'], 'pending')
        return result, operation['operation_id']

    def test_existing_request_remains_unchanged(self):
        """Existing request hashes and cold generic unknown outcomes remain stable."""
        with tempfile.TemporaryDirectory() as root:
            result, _operation = self.run_job(root, 'headers')
        self.assertNotIn('network_diagnostic', result)
        self.assertEqual(result['rows'][0]['known_card_result']['reason_code'], 'card_operation_unknown')

    def test_scoped_trace_survives_cold_control(self):
        """Closed results distinguish transport phases without promoting quote or send certainty."""
        scenarios = {
            'headers': ('direct', 'headers', 'completed', 'none'),
            'waiting_headers': ('direct', 'waiting_headers', 'pending', 'none'),
            'dns': ('direct', 'dns', 'failed', 'name_not_resolved'),
            'tcp': ('direct', 'tcp', 'failed', 'connection_refused'),
            'tls': ('direct', 'tls', 'failed', 'tls_protocol'),
            'proxy': ('proxy', 'unknown', 'unknown', 'proxy_scope'),
            'late_only': ('direct', 'unknown', 'unknown', 'unbound_phase'),
            'ambiguous': ('unknown', 'unknown', 'unknown', 'invalid_trace'),
            'incomplete': ('unknown', 'unknown', 'unknown', 'invalid_trace'),
            'wrong_url': ('unknown', 'unknown', 'unknown', 'invalid_trace'),
        }
        for scenario, expected in scenarios.items():
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as root:
                result, operation = self.run_job(root, scenario, opt_in=True)
                summary = result['network_diagnostic']
                self.assertEqual(summary['job_id'], result['job_id'])
                self.assertEqual(summary['operation_id'], operation)
                self.assertEqual(tuple(summary[key] for key in ('route','stage','state','reason')), expected)
                self.assertNotIn('PRIVATE', json.dumps(summary))
                self.assertNotIn('http_status', summary)
                self.assertNotIn('request_sent', summary)
                self.assertIsNone(result['rows'][0]['known_card_result']['observation_id'])

    def test_diagnostic_flag_is_true_only(self):
        """Explicit false is refused and does not change legacy command hashes."""
        with tempfile.TemporaryDirectory() as root:
            self.run_job(root, 'headers', opt_in=False)

    def test_opt_in_refuses_http_before_reservation(self):
        """A changed supplier policy cannot turn a diagnostic into an HTTP attempt."""
        with tempfile.TemporaryDirectory() as root:
            result, _operation = self.run_job(root, 'headers', opt_in=True, method='http')
        self.assertNotIn('network_diagnostic', result)
        self.assertEqual(result['rows'][0]['known_card_result']['reason_code'],
                         'known_card_diagnostic_requires_browser')

    def test_control_refuses_unbound_or_nonterminal_summary(self):
        """Bind exact job, operation, target and terminal fence at the real CONTROL boundary."""
        from .runner_protocol import known_card_diagnostic_operation

        with tempfile.TemporaryDirectory() as root:
            control = RunnerControl(Path(root), SEAL)
            with control.lifecycle_fence(VM, 'start', 'fixture-control') as lifecycle:
                lifecycle.publish_intent('fixture-control-start')
                control.reconcile_lifecycle(lifecycle, 'running')
            payload = dict(positions=[{}], targets=[{'index': 0, 'url': URL}], extract=False,
                           network_diagnostic=True)
            job = control.enqueue(dict(version=1, kind='known_cards', payload=payload),
                                  'netlog-control-boundary', 'server-basic:fixture')
            claim = control.claim('fixture-runner', SEAL)
            token, fence = claim['lease_token'], claim['fence']
            control.begin(job, token, fence)
            operation = known_card_diagnostic_operation(job, URL)
            toolsafe = dict(receipt('timeout', 10000, reason='invalid_trace'), job_id=job,
                            operation_id=operation, storage_state_loaded=False,
                            phase='navigation_returned', availability='unavailable')
            row = dict(index=0, known_card_result=dict(url=URL, observation_id=None))
            good = dict(job_id=job, status='done', known_cards_scope_complete=True, rows=[row],
                        report_unavailable=True, business_complete=False, network_diagnostic=toolsafe)

            with self.assertRaisesRegex(DispatchError, 'terminal_only'):
                control.checkpoint(job, token, fence, 1, good)
            with self.assertRaisesRegex(DispatchError, 'fence_lost'):
                control.complete(job, token, fence + 1, [], good, 'done')
            for fields in ({'job_id': 'b' * 12}, {'operation_id': 'b' * 32}, {'http_status': 403}):
                with self.subTest(fields=fields), self.assertRaises(DispatchError):
                    control.complete(job, token, fence, [], dict(good, network_diagnostic=dict(toolsafe, **fields)), 'done')
            wrong_target = dict(row, known_card_result=dict(url=URL + '/different', observation_id=None))
            with self.assertRaisesRegex(DispatchError, 'binding_invalid'):
                control.complete(job, token, fence, [], dict(good, rows=[wrong_target]), 'done')
            with self.assertRaisesRegex(DispatchError, 'binding_invalid'):
                control.complete(job, token, fence, [], good, 'uncertain')
            self.assertNotIn('network_diagnostic', control.public(job))
            with self.assertRaisesRegex(DispatchError, 'binding_invalid'):
                control.cancel(job)
                control.complete(job, token, fence, [], good, 'done')
            self.assertNotIn('network_diagnostic', control.public(job))

    def test_lost_terminal_ack_preserves_single_cold_result(self):
        """A lost terminal reply leaves the exact summary readable without repeat."""
        with tempfile.TemporaryDirectory() as root:
            result, operation = self.run_job(root, 'headers', opt_in=True, lost_ack=True)
        self.assertEqual(result['network_diagnostic']['operation_id'], operation)
        self.assertEqual(result['network_diagnostic']['stage'], 'headers')

    def test_diagnostic_command_has_exactly_one_target_and_no_model(self):
        """The closed control command cannot widen diagnostic scope or accept a false flag."""
        from .runner_protocol import ProtocolError, command

        payload = dict(positions=[{}], targets=[{'index': 0, 'url': URL}], extract=False,
                       network_diagnostic=True)
        command(dict(version=1, kind='known_cards', payload=payload))
        for change in (
            {'network_diagnostic': 1},
            {'extract': True},
            {'positions': [{}, {}], 'targets': payload['targets'] + [{'index': 1, 'url': URL+'/different'}]},
        ):
            with self.subTest(change=change), self.assertRaises(ProtocolError):
                command(dict(version=1, kind='known_cards', payload=dict(payload, **change)))
        self.assertNotIn('network_diagnostic', app.KnownNewCaptureRequest.model_fields)
