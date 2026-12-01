"""Verify Cloud.ru HTTP facts across the actual adapter, guard and saved terminal state."""

from contextlib import contextmanager
import json
import unittest
from unittest.mock import patch

import httpx


MODEL = 'fixture/model-with-context'
JOB = '0123456789ab'
KEY = '913612d892c444e98c779272d67acd1c'
REQUEST_ID = 'e38fb451-a7df-4d35-a026-450b8861a3e6'
URL = 'https://foundation-models.api.cloud.ru/v1/chat/completions'
PRIVATE_PROMPT = 'offline fixture private prompt'
LOG = 'engine.cloudru'


class CloudruHttpDiagnosticTests(unittest.TestCase):
    """Keep actual HTTP observations distinct from arbitrary provider inputs and outcomes."""

    @contextmanager
    def adapter(self, handler):
        """Replace only the physical HTTP transport and provide a synthetic private credential."""
        from . import cloudru, provider_transport
        real_client = httpx.Client

        def client(**kwargs):
            """Use native HTTPX hooks on an in-process, outbound-free response transport."""
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        with patch.object(cloudru.settings, 'cloudru_api_key', KEY), \
                patch.object(cloudru.settings, 'cloudru_base_url', URL.removesuffix('/chat/completions')), \
                patch.object(cloudru.settings, 'cloudru_proxy_server', ''), \
                patch.object(provider_transport.httpx, 'Client', client):
            yield

    def assert_bound_reply(self, diagnostic, status, model):
        """Compare optional Cloud.ru metadata to the response attempt on the same error."""
        detail = diagnostic['cloudru_http_error']
        self.assertEqual(detail['http_status'], status)
        self.assertEqual(detail['model_id'], model)
        last = diagnostic['provider_transport_attempts'][-1]
        self.assertEqual(last['provider'], 'cloudru')
        self.assertEqual(last['outcome'], 'response')
        self.assertEqual(detail['logical_id'], last['logical_id'])
        self.assertEqual(detail['transport_attempt'], last['ordinal'])
        return detail

    def test_native_first_stop_and_log_preserve_only_safe_404_observations(self):
        """Native acquisition latches one safe Cloud error and persists it under the original job."""
        from . import cloudru
        from .research_publication import IntegrationStore
        from .schemas import PositionIn
        from .test_catalogue_unknown import CatalogueUnknownTests
        fixture = CatalogueUnknownTests('test_global_provider_stop_keeps_durable_unknown_and_no_card_calls')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        calls = []

        def not_found(request):
            """Return genuine HTTP status and synthesize secret echoes outside safe fields."""
            calls.append(json.loads(request.content)['model'])
            self.assertEqual(request.headers['authorization'], 'Bearer ' + KEY)
            return httpx.Response(404, headers={'x-request-id': REQUEST_ID,
                                  'x-correlation-id': KEY.upper(), 'authorization': KEY,
                                  'x-private-extra': PRIVATE_PROMPT},
                                  json={'error': {'code': 'model_not_found',
                                                  'type': 'invalid_request_error',
                                                  'message': PRIVATE_PROMPT + KEY}})

        def capture(*args, **kwargs):
            """Reach the actual Cloud.ru failure through the native acquisition's guard."""
            return cloudru._request({'model': MODEL, 'messages': [
                {'role': 'user', 'content': PRIVATE_PROMPT},
            ]}, 10, compatible_models='deepseek-ai/DeepSeek-V4-Pro', model_kind='text_fast')

        position = PositionIn(number=1, name='Cable', type_mark='ABC123', unit='м', qty=1)
        with self.adapter(not_found), self.assertLogs(LOG) as messages:
            native, _ = fixture.job([position], capture=capture)
        self.assertEqual(calls, [MODEL])
        job = native['job_id']
        cold = IntegrationStore(fixture.root / 'jobs')
        self.addCleanup(cold.close)
        state = cold.public(job)
        detail = self.assert_bound_reply(state['first_stop'], 404, MODEL)
        self.assertEqual((detail['job_id'], detail['endpoint_host'], detail['endpoint_path']),
                         (job, 'foundation-models.api.cloud.ru', '/v1/chat/completions'))
        self.assertEqual((detail['provider_code'], detail['provider_type'], detail['request_id']),
                         ('model_not_found', 'invalid_request_error', REQUEST_ID))
        self.assertNotIn('correlation_id', detail)
        log, = messages.output
        self.assertEqual(json.loads(log.split('Cloud.ru HTTP error ', 1)[1]), detail)
        self.assertEqual(state['status'], 'error')
        self.assertNotIn(KEY, json.dumps(state).lower())
        self.assertNotIn(KEY, log.lower())
        self.assertNotIn(PRIVATE_PROMPT, log + json.dumps(state))

    def test_reply_envelopes_and_routes_only_emit_closed_metadata(self):
        """Malformed, large, or secret-shaped provider fields cannot enter exportable metadata."""
        from .cloudru import _ERROR_BODY_LIMIT, _http_error_diagnostic
        for reply, body_kind in (
            (httpx.Response(404, text='<html>' + KEY), 'non_json'),
            (httpx.Response(404, headers={'content-type': 'application/json'}, content=b'{invalid'), 'invalid_json'),
            (httpx.Response(404, json={'error': {'message': 'x' * _ERROR_BODY_LIMIT}}), 'too_large'),
            (httpx.Response(404, json={'error': {'type': KEY, 'code': 'not-an-allowed-code'}}), 'json'),
        ):
            with self.subTest(body_kind=body_kind):
                detail = _http_error_diagnostic(reply, url=URL, model=MODEL, job_id=JOB, secret=KEY)
                self.assertEqual(detail['body_kind'], body_kind)
                self.assertNotIn('provider_code', detail)
                self.assertNotIn('provider_type', detail)
                self.assertNotIn(KEY, json.dumps(detail))
        for route in (URL + '?credential=' + KEY, URL + '#' + KEY, ' ' + URL,
                      'https://' + KEY + '@foundation-models.api.cloud.ru/v1/chat/completions',
                      'https://private.gateway.invalid/' + KEY):
            with self.subTest(route_kind=route[:8]):
                response = httpx.Response(404, json={'error': {'code': 'model_not_found'}}, headers=[
                    ('x-request-id', REQUEST_ID), ('x-request-id', REQUEST_ID),
                    ('x-correlation-id', REQUEST_ID + '\r\nprivate'),
                ])
                detail = _http_error_diagnostic(response, url=route, model=KEY,
                                                job_id='malformed', secret=KEY)
                self.assertEqual(detail['endpoint_route'], 'custom_or_unrecognized')
                self.assertTrue({'endpoint_host', 'endpoint_path', 'model_id', 'job_id',
                                 'request_id', 'correlation_id'}.isdisjoint(detail))
                self.assertNotIn(KEY, json.dumps(detail))

    def test_transient_and_account_diagnostics_keep_existing_policy(self):
        """Retain safe response metadata across existing local and global exception contracts."""
        from . import cloudru, llm
        for status, expected in ((503, llm.LLMOperationFailed), (401, llm.LLMAccountError)):
            guard = llm.LLMRequestGuard()

            def reject(request):
                """Return a typed provider response only for the current subcase."""
                return httpx.Response(status, headers={'x-correlation-id': REQUEST_ID},
                                      json={'error': {'type': 'server_error'}})

            with self.subTest(status=status), self.adapter(reject), llm.llm_request_scope(guard), \
                    self.assertLogs(LOG), self.assertRaises(expected) as caught:
                cloudru._request({'model': MODEL}, 10)
            detail = self.assert_bound_reply(caught.exception.diagnostic(), status, MODEL)
            self.assertNotIn('job_id', detail)
            self.assertEqual(detail['correlation_id'], REQUEST_ID)
            if status == 503:
                self.assertIsNone(guard.failure)
            else:
                self.assertIs(guard.failure, caught.exception)

    def test_http_facts_bind_to_final_reply_after_a_pre_send_transport_failure(self):
        """Associate the status with the response attempt after a proven transport reconnect."""
        from .cloudru import _http_error_diagnostic
        from .provider_transport import ProviderAttempt
        reply = httpx.Response(404, json={'error': {'code': 'model_not_found'}})
        logical_id = 'e' * 32
        reply.provider_attempts = (
            ProviderAttempt(logical_id, 'cloudru', 1, 'tcp_connect', 'error',
                            'ConnectTimeout', 1., .01, False, True),
            ProviderAttempt(logical_id, 'cloudru', 2, 'endpoint_response', 'response',
                            '', 2., .02, True, False),
        )
        observed = _http_error_diagnostic(reply, url=URL, model=MODEL, job_id=JOB, secret=KEY)
        self.assertEqual((observed['logical_id'], observed['transport_attempt'], observed['http_status']),
                         (logical_id, 2, 404))

    def test_transient_log_identifies_rejected_model_even_if_reserve_succeeds(self):
        """A later successful compatible model cannot overwrite the failed attempt's identity."""
        from . import cloudru
        calls = []

        def reserve_after_error(request):
            """Return a 503 once, then an ordinary successful completion."""
            calls.append(json.loads(request.content)['model'])
            if len(calls) == 1:
                return httpx.Response(503, json={'error': {'code': 'all_providers_exhausted'}})
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop',
                                          'message': {'content': '{"value":1}'}}]})

        with self.adapter(reserve_after_error), self.assertLogs(LOG) as messages:
            result = cloudru._request({'model': MODEL}, 10, model_kind='text_fast',
                                      compatible_models='deepseek-ai/DeepSeek-V4-Pro')
        self.assertEqual(calls, [MODEL, 'deepseek-ai/DeepSeek-V4-Pro'])
        self.assertEqual(result.model_id, calls[1])
        log, = messages.output
        detail = json.loads(log.split('Cloud.ru HTTP error ', 1)[1])
        self.assertEqual((detail['model_id'], detail['provider_code']), (MODEL, 'all_providers_exhausted'))

    def test_observer_failure_and_non_http_transport_preserve_classification(self):
        """An observer exception cannot change first-stop and non-HTTP errors gain no HTTP facts."""
        from . import cloudru, llm

        def rejected(request):
            """Return 404 before simulating a failure in passive diagnostics."""
            return httpx.Response(404)

        with self.adapter(rejected), \
                patch.object(cloudru, '_http_error_diagnostic', side_effect=ValueError(PRIVATE_PROMPT)), \
                patch.object(cloudru._LOG, 'warning', side_effect=OSError(PRIVATE_PROMPT)), \
                self.assertRaises(llm.LLMUnavailable) as caught:
            cloudru._request({'model': MODEL}, 10)
        self.assertEqual(caught.exception.diagnostic()['cloudru_http_error'], {'http_status': 404})

        def timed_out(request):
            """Model a transport failure before any provider HTTP response is available."""
            raise httpx.ReadTimeout(PRIVATE_PROMPT)

        with self.adapter(timed_out), patch.object(cloudru._LOG, 'warning') as log, \
                self.assertRaises(llm.LLMOperationFailed) as caught:
            cloudru._request({'model': MODEL}, 10)
        log.assert_not_called()
        self.assertNotIn('cloudru_http_error', caught.exception.diagnostic())
