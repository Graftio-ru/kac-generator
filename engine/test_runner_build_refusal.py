"""Exercise ordinary build refusal diagnostics and artifact publication through cold CONTROL."""

from contextlib import ExitStack
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import HTTPException
from openpyxl import load_workbook
from PIL import Image

from . import app as native, config, pipeline
from .final_eligibility import FinalEligibilityRefused
from .requisites.supplier import make_seller_evidence, seller_source
from .runner_control import DispatchError, RunnerControl
from .runner_executor import DirectControl, NativeResearchRunner, RunnerExecutionError
from .runner_protocol import digest
from .schemas import PositionIn
from .search.acquisition_source_intent import components
from .search.catalogue import CatalogueStore, ImageEvidence, SourceObservation, identity_for_position

SELLER_INNS = ('7707083893', '7701677700', '7842224734')
PRICES = (100, 200, 300)


class BuildRefusalDiagnosticTests(unittest.TestCase):
    """Use real build gates with a generated catalogue and disposable CONTROL."""

    def setUp(self):
        """Install isolated authenticated ASGI, temporary stores and an already running fixture lease."""
        from .test_runner_dispatch378 import HUMAN, RemoteAPI378Tests

        self.api = RemoteAPI378Tests()
        self.api.setUp()
        self.addCleanup(self.api.doCleanups)
        self.root = self.api.root
        self.cache = self.root / 'build-cache'
        self.cache.mkdir()
        self.output = self.root / 'build-output'
        self.output.mkdir()
        self.now = time.time()
        self.seal = digest(components(Path(__file__).parent))
        self.control = self.running_control('build-dispatch')
        self.store = CatalogueStore(self.root / 'catalogue.sqlite3')
        self.position = PositionIn(number=23, name='Изделие', type_mark='ABC123', unit='шт', qty=14)
        self.headers = HUMAN
        self.job = None

    def clock(self):
        """Return the fixture clock so a real CONTROL claim can expire without sleeping."""
        return self.now

    def running_control(self, name):
        """Create a fresh CONTROL store with a simulated running lifecycle."""
        control = RunnerControl(self.root / name, self.seal, clock=self.clock)
        with control.lifecycle_fence('fixture-vm', 'start', 'fixture-start') as grant:
            grant.publish_intent('fixture-intent')
            control.reconcile_lifecycle(grant, 'running')
        return control

    def publish_prices(self, *, missing_png=False):
        """Publish three distinct seller prices and optional local PNG bytes through native storage."""
        identity = identity_for_position(self.position)
        hosts = [f'seller-{index}.test' for index in range(len(SELLER_INNS))]
        admission = self.store.acquire_unknown(identity, hosts, owner='fixture')
        for index, (host, price, inn) in enumerate(zip(hosts, PRICES, SELLER_INNS)):
            self.publish_quote(identity, admission, host, price, inn,
                               keep_png=not (missing_png and index == 0))
        self.assertTrue(self.store.finish_acquisition(admission))

    def publish_quote(self, identity, admission, host, price, inn, *, keep_png):
        """Store one native quote with independent seller provenance and a hash-bound generated PNG."""
        observation_id = f'{price:032x}'
        url = f'https://{host}/product/ABC123'
        name = f'Продавец {price}'
        title = 'Изделие ABC123'
        text = f'{title}\nАртикул: ABC123\nЦена {price} руб. с НДС\nза 1 шт'
        observed_at = time.time()
        path = self.cache / (observation_id + '.png')
        Image.new('RGB', (40, 30), (price % 255, 0, 0)).save(path)
        raw = path.read_bytes()
        png_hash = sha256(raw).hexdigest()
        context = dict(version=1, role='review_context', filename=path.name, url=url, sha256=png_hash,
                       captured_at=observed_at, width=40, height=30, document_width=40, document_height=30,
                       truncated=False)
        image = ImageEvidence(observation_id, url, observed_at, 'captured', sha256=png_hash,
                              local_path=path.name, size=len(raw), captured_at=observed_at,
                              context_evidence=context)
        seller = seller_source('approved_supplier_reference', 'seller', name, inn, source_url=url,
                               source_sha256='a'*64, source_observed_at=observed_at, role_text='Продавец',
                               binding=dict(product_url=url, captured_at=observed_at,
                                            source_ref='fixture-supplier-list', row_sha256='a'*64))
        observation = SourceObservation(
            observation_id, identity, host, url, url, observed_at, 'supplier_rendered', title, 'ABC123',
            text, sha256(text.encode()).hexdigest(), price, 'RUB', 'included', 'шт', 1, None, '',
            'in_stock', 'observed', name, inn, image, 'catalogue-v1',
            seller_evidence=make_seller_evidence(url, observed_at, [seller]))
        self.assertTrue(self.store.append_observation(identity.key, observation,
                                                       acquisition=admission, coverage_status='found'))
        if not keep_png:
            path.unlink()

    def queue_build(self, positions=None, *, source_outcomes=()):
        """Submit one human ordinary build over ASGI and claim its sealed command."""
        body = dict(object_name='Проверка КАЦ', skip_search=True, use_tsn=False,
                    positions=positions or [self.position.model_dump(mode='json')],
                    source_outcomes=list(source_outcomes))
        with patch.object(native, '_runner_store', return_value=self.control):
            result = self.api.client.post('/build', json=body,
                headers={**self.headers, 'Idempotency-Key': 'fixture-normal-build-refusal'})
        self.assertEqual(result.status_code, 200, result.text)
        self.job = result.json()['job_id']
        claim = self.control.claim('fixture-runner', self.seal)
        self.assertEqual(claim['job_id'], self.job)
        self.assertEqual(claim['request']['kind'], 'build')
        return claim

    def execute(self, claim, *, native_build=None):
        """Run the actual native dispatcher with no provider transport or real catalogue."""
        with ExitStack() as stack:
            stack.enter_context(patch.object(native, '_catalogue_store', return_value=self.store))
            stack.enter_context(patch.object(config, 'CACHE_DIR', self.cache))
            stack.enter_context(patch.object(native, 'CACHE_DIR', self.cache))
            stack.enter_context(patch.object(native, 'OUTPUT_DIR', self.output))
            stack.enter_context(patch.object(pipeline, 'OUTPUT_DIR', self.output))
            stack.enter_context(patch.object(native, '_browser_factory',
                                            side_effect=AssertionError('unexpected supplier I/O')))
            stack.enter_context(patch.object(native, '_catalogue_image_store',
                                            side_effect=AssertionError('unexpected image transport')))
            if native_build is not None:
                stack.enter_context(patch.object(native, '_build_native', side_effect=native_build))
            return NativeResearchRunner(self.root / 'runner', DirectControl(self.control), native,
                                        clock=self.clock).execute(claim, self.seal)

    def cold_get(self, suffix=''):
        """Read the ordinary endpoint from a newly opened CONTROL store without catalogue access."""
        cold = RunnerControl(self.control.root, self.seal, clock=self.clock)
        with (patch.object(native, '_runner_store', return_value=cold),
              patch.object(native, '_catalogue_store', side_effect=AssertionError('cold catalogue access'))):
            return self.api.client.get('/jobs/' + self.job + suffix, headers=self.headers)

    def assert_refusal(self):
        """Verify that a settled refusal has no published artifacts or downloadable KAC."""
        response = self.cold_get()
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['error_code'], 'runner_build_validation_refused')
        self.assertTrue(result['preflight_refused'])
        self.assertEqual(result['downloads'], [])
        self.assertEqual(self.cold_get('/download/kac').status_code, 404)
        return result

    def test_native_eligible_counts_cross_cold_control(self):
        """Retain the actual final 2/3 count for an existing row with one missing PNG."""
        self.publish_prices(missing_png=True)
        self.execute(self.queue_build())
        result = self.assert_refusal()
        self.assertEqual(result['build_preflight_diagnostic'], {
            'code': 'final_document_not_ready',
            'positions': [{'position': 23, 'eligible': 2, 'required': 3}], 'truncated': False,
        })
        self.assertIn('№23: 2 из 3', result['error'])

    def test_native_unknown_catalogue_positions_are_bounded(self):
        """Preserve native unknown positions and report when the response truncates the list."""
        positions = [dict(number=number, name='Изделие', type_mark='ABC123') for number in range(1, 66)]
        self.execute(self.queue_build(positions))
        result = self.assert_refusal()
        self.assertEqual(result['build_preflight_diagnostic'], {
            'code': 'catalogue_acquisition_required', 'positions': list(range(1, 65)), 'truncated': True,
        })
        self.assertIn('заполните каталог', result['error'])

    def test_untyped_native_request_rejection_stays_generic(self):
        """An existing source review refusal does not publish a guessed eligibility result."""
        self.publish_prices()
        self.execute(self.queue_build(source_outcomes=[{'status': 'error'}]))
        result = self.assert_refusal()
        self.assertNotIn('build_preflight_diagnostic', result)

    def test_forged_and_foreign_details_fall_back_without_leaking(self):
        """A shaped payload, wrong position, or malformed typed count cannot grant a diagnostic."""
        from .final_eligibility import CatalogueAcquisitionRequired

        for case in ('untyped', 'foreign', 'repeated', 'malformed'):
            with self.subTest(case=case):
                self.control = self.running_control(case)

                def rejected(*_args, **_kwargs):
                    """Emulate an invalid producer payload at the existing pre-pipeline boundary."""
                    positions = {'foreign': [24], 'repeated': [23, 23]}.get(case, [23])
                    detail = dict(code='catalogue_acquisition_required', reason='PRIVATE', positions=positions)
                    if case == 'untyped':
                        raise HTTPException(422, detail)
                    if case in {'foreign', 'repeated'}:
                        raise HTTPException(422, detail) from CatalogueAcquisitionRequired()
                    raise HTTPException(422, 'PRIVATE') from FinalEligibilityRefused(
                        'PRIVATE', [{'position': 23, 'eligible': 3, 'required': 3}])

                self.execute(self.queue_build(), native_build=rejected)
                result = self.assert_refusal()
                self.assertNotIn('build_preflight_diagnostic', result)
                self.assertNotIn('PRIVATE', result['error'])

    def test_cancel_or_expired_lease_blocks_refusal_publication_and_replay(self):
        """A real lost lease or cancellation beats even a known native refusal."""
        original = native._build_native
        for action in ('cancel', 'expire'):
            with self.subTest(action=action):
                self.control = self.running_control(action)

                def lose_authority(*args, **kwargs):
                    """Let native fail, then revoke its claim before the terminal heartbeat."""
                    try:
                        return original(*args, **kwargs)
                    except HTTPException:
                        if action == 'cancel':
                            self.control.cancel(self.job)
                        else:
                            self.now += self.control.lease_seconds + 1
                        raise

                claim = self.queue_build()
                with self.assertRaises((DispatchError, RunnerExecutionError)):
                    self.execute(claim, native_build=lose_authority)
                result = self.cold_get().json()
                self.assertNotIn('build_preflight_diagnostic', result)
                self.assertEqual(result['downloads'], [])
                self.assertEqual(self.cold_get('/download/kac').status_code, 404)
                with self.assertRaisesRegex(RunnerExecutionError, 'already_attempted'):
                    self.execute(claim, native_build=lose_authority)

    def test_three_proven_sellers_keep_ordinary_cold_documents(self):
        """The normal KAC and ZIP still contain all three independent, bound offers."""
        self.publish_prices()
        self.execute(self.queue_build())
        result = self.cold_get().json()
        self.assertEqual(result['status'], 'done')
        self.assertNotIn('build_preflight_diagnostic', result)
        self.assertEqual(len(result['downloads']), 4)
        kac = self.cold_get('/download/kac')
        self.assertEqual(kac.status_code, 200)
        workbook = load_workbook(BytesIO(kac.content), read_only=True)
        try:
            rows = list(workbook.worksheets[0].iter_rows(min_row=9, max_row=11, values_only=True))
            self.assertEqual([row[6] for row in rows], list(PRICES))
            self.assertEqual([str(row[12]) for row in rows], list(SELLER_INNS))
        finally:
            workbook.close()
        package = self.cold_get('/download/research_package')
        self.assertEqual(package.status_code, 200)
        with ZipFile(BytesIO(package.content)) as archive:
            photos = {sha256(archive.read(name)).hexdigest() for name in archive.namelist()
                      if name.endswith('.png')}
        expected = {sha256(path.read_bytes()).hexdigest() for path in self.cache.glob('*.png')}
        self.assertEqual(len(expected), 3)
        self.assertEqual(photos, expected)
