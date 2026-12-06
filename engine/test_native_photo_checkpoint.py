"""Verify an ordinary scheduled selected-photo refusal through cold CONTROL."""

import asyncio
import hashlib
import json
import os
import threading
import time
import unittest
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from httpx import ASGITransport, AsyncClient
from openpyxl import load_workbook

from engine import app
from engine.runner_control import RunnerControl
from engine.runner_executor import DirectControl, NativeResearchRunner
from engine.runner_protocol import digest, public_snapshot
from engine.search import agent
from engine.search.catalogue_images import CatalogueImageStore
from engine.search.search_engine import DiscoveryURLs
from engine.search.supplier_health_store import Outcome, SupplierHealthStore
from engine import test_selected_catalogue_proofs


class CheckpointObserver(DirectControl):
    """Observe the real CONTROL checkpoint ACK before letting synthetic discovery finish."""

    def __init__(self, control, selected_url):
        """Bind the witness to one exact synthetic card URL."""
        super().__init__(control)
        self.selected_url = selected_url
        self.ready = threading.Event()
        self.receipt = None

    def action(self, job, action, token, fence, **fields):
        """Delegate without altering requests or responses, then record committed proof."""
        response = super().action(job, action, token, fence, **fields)
        if action != 'checkpoint' or self.ready.is_set():
            return response
        snapshot = fields['public_snapshot']
        row = snapshot['rows'][0] if snapshot['rows'] else None
        if not row:
            return response
        matched = [
            attempt for attempt in row.get('catalogue_refresh_attempts', [])
            if attempt['url'] == self.selected_url
            and attempt['reason'].startswith('selected_proof_failed:')
        ]
        if not matched:
            return response
        attempt, = matched
        if response != {'persisted': True, 'cancel_requested': False}:
            raise AssertionError('Expected native CONTROL checkpoint acknowledgement')
        cold = RunnerControl(self.control.root, self.control.seal)
        current = cold.public(job)
        if current['dispatch_state'] != 'started' or attempt not in current['rows'][0]['catalogue_refresh_attempts']:
            raise AssertionError('Acknowledged attempt absent from cold checkpoint')
        with cold.tx() as database:
            stored = database.execute('SELECT fence,sequence,snapshot FROM dispatch WHERE id=?', (job,)).fetchone()
        stored_sha256 = hashlib.sha256(stored['snapshot'].encode()).hexdigest()
        if (stored['fence'], stored['sequence'], stored_sha256) != (
            fence, fields['sequence'], digest(public_snapshot(snapshot, job)),
        ):
            raise AssertionError('Cold storage checkpoint fence, sequence or bytes changed')
        self.receipt = dict(job_id=job, fence=fence, sequence=fields['sequence'],
                            transmitted_snapshot_sha256=digest(snapshot), stored_snapshot_sha256=stored_sha256,
                            ack=response,
                            catalogue_attempt=attempt, cold_dispatch_state=current['dispatch_state'])
        self.ready.set()
        return response


class NativePhotoCheckpointTests(unittest.TestCase):
    """Use native scheduling and photo admission with disposable supplier and CONTROL stores."""

    def test_selected_cooldown_survives_checkpoint_stop_and_export(self):
        """Preserve one safe refusal through current selection, progress ACK and final downloads."""
        seeds = test_selected_catalogue_proofs.SelectedProofTests()
        seeds.setUp()
        self.addCleanup(seeds.doCleanups)
        missing_photo = seeds.source(0, 130)
        seeds.source(1, 120, photo=True)
        seeds.source(2, 140, photo=True)
        self.assertTrue(seeds.store.finish_acquisition(seeds.admission))
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        seal = 'a' * 64
        control = RunnerControl(root / 'control', seal, lease_seconds=1800)
        observer = CheckpointObserver(control, missing_photo.url)
        health = SupplierHealthStore(seeds.root / 'supplier_health.sqlite3', cooldown_seconds=60)
        prior = health.acquire('s0.test')
        self.assertTrue(health.finish(prior, Outcome.NETWORK_TIMEOUT))
        self.set_power(control, 'start', 'running')
        request = dict(positions=[seeds.p.model_dump(mode='json')], acquisition_mode='missing_data')
        job = control.enqueue(request, 'native_selected_photo_cooldown_01', 'fixture')
        claim = control.claim('native-fixture', seal)
        self.run_native(root, seal, control, observer, seeds, claim)
        self.set_power(control, 'stop', 'stopped')
        cold = RunnerControl(root / 'control', seal)
        self.assertEqual(cold.power_demand()['lifecycle']['phase'], 'STOPPED')
        public, workbook, package = self.download(cold, job)
        self.assertEqual(public['dispatch_state'], 'done')
        row = public['rows'][0]
        self.assertEqual(row['proof_ready_sources'], 2)
        self.assertEqual([offer['price_with_vat'] for offer in row['offers']], [120, 130, 140])
        self.assertEqual(len({offer['inn'] for offer in row['offers']}), 3)
        attempt = observer.receipt['catalogue_attempt']
        self.assertIn(attempt, row['catalogue_refresh_attempts'])
        native_cold = type(seeds.store)(seeds.store.path)
        self.assertIn(attempt, native_cold.lookup(seeds.identity)['refresh_attempts'])
        self.check_workbook(row, attempt, workbook, package)
        self.write_evidence(public, observer.receipt, workbook, package)
        self.check_admission(row, attempt, missing_photo.url, job)

    def run_native(self, root, seal, control, observer, seeds, claim):
        """Run the real app scheduler with synthetic discovery and browser boundaries."""
        job = claim['job_id']
        runner = NativeResearchRunner(root / 'runner', observer, app, heartbeat_seconds=.05)
        discovery_calls = []

        @contextmanager
        def browser_fixture():
            """Provide the scheduler adapter without starting a browser process."""
            yield object()

        def empty_discovery(query, hosts, **kwargs):
            """Let the real background publisher ACK after the selected refusal and before completion."""
            discovery_calls.append((query, tuple(hosts)))
            if not observer.ready.wait(4):
                raise AssertionError('No real checkpoint containing the exact photo attempt')
            return DiscoveryURLs([], host_observations={
                host: dict(origin='response', window='below_limit', observed_at=time.time(),
                           candidate_count=0, candidate_urls=[], diagnostics=[])
                for host in hosts
            })

        with (
            patch.object(app, 'RESEARCH_JOB_DIR', root / 'native'),
            patch.object(app, 'CACHE_DIR', seeds.root),
            patch.object(app, '_catalogue_store', return_value=seeds.store),
            patch.object(app, '_catalogue_image_store', return_value=CatalogueImageStore(seeds.root)),
            patch.object(app, '_browser_factory', side_effect=browser_fixture),
            patch('engine.search.whitelist.whitelist_hosts', return_value=seeds.hosts),
            patch('engine.search.whitelist.fallback_hosts', return_value=[]),
            patch('engine.search.search_engine.search_on_sites', side_effect=empty_discovery),
            patch.object(agent, '_capture_rendered_card', side_effect=AssertionError('unexpected supplier page entry')),
            patch.object(app, '_launch_research_job', side_effect=AssertionError('unexpected second launch')),
        ):
            try:
                complete = runner.execute(claim, seal)
                terminal = control.public(job)
                self.assertEqual(complete['state'], 'done', {
                    key: value for key, value in terminal.items()
                    if key not in {'rows', 'configured_hosts', 'primary_hosts', 'fallback_hosts'}
                })
            finally:
                app._research_store().close()
                app.RESEARCH_JOBS.pop(job, None)
                app._RESEARCH_INPUTS.pop(job, None)
        self.assertTrue(discovery_calls)
        self.assertIsNotNone(observer.receipt)

    def check_admission(self, row, attempt, selected_url, job):
        """Require one proved no-send event joined to its original unsettled operation."""
        diagnostic = attempt.get('selected_photo_deferred')
        self.assertIsNotNone(diagnostic, 'ordinary scheduler checkpoint retained generic deferral only')
        self.assertEqual(diagnostic['job_id'], job)
        reservation, = [
            entry['card_operation'] for entry in row['catalogue_refresh_attempts']
            if entry['url'] == selected_url
            and (entry.get('card_operation') or {}).get('operation_id') == diagnostic['operation_id']
        ]
        self.assertEqual(reservation['state'], 'pending')
        self.assertEqual(reservation['evidence']['selected_photo_job_id'], job)
        self.assertEqual(diagnostic['stage'], 'supplier_admission')
        self.assertIs(diagnostic['request_sent'], False)
        self.assertEqual(diagnostic['check']['reason_code'], 'supplier_cooldown')
        self.assertEqual(diagnostic['check']['failure_code'], 'network_timeout')
        self.assertGreater(diagnostic['check']['retry_at'], diagnostic['check']['deferred_at'])
        for expected in ('supplier_cooldown', 'network_timeout', 'запрос не отправлен',
                         job, diagnostic['operation_id']):
            self.assertIn(expected, attempt['reason'])

    @staticmethod
    def set_power(control, action, state):
        """Persist a simulated lifecycle transition through CONTROL's native fence."""
        with control.lifecycle_fence('fixture-vm', action, 'fixture-' + action) as grant:
            grant.publish_intent('intent-' + action)
            control.reconcile_lifecycle(grant, state)

    def download(self, cold, job):
        """Use the actual ASGI HTTP routes with RUNNER access blocked."""
        async def read_control():
            """Read the frozen job and verify bytes from the registered download routes."""
            async with AsyncClient(transport=ASGITransport(app=app.app), base_url='http://control.test') as client:
                status = await client.get(f'/research/{job}')
                status.raise_for_status()
                public = status.json()
                files = {}
                for entry in public['downloads']:
                    response = await client.get(entry['url'])
                    response.raise_for_status()
                    raw = response.content
                    self.assertEqual(len(raw), entry['bytes'])
                    self.assertEqual(hashlib.sha256(raw).hexdigest(), entry['sha256'])
                    files[entry['name']] = raw
            return public, files['supplier-research-summary.xlsx'], files['supplier-research-package.zip']

        with (
            patch.object(app, '_remote_control', return_value=True),
            patch.object(app, '_runner_store', return_value=cold),
            patch.object(app, '_research_store', side_effect=AssertionError('no native RUNNER reads')),
            patch.object(app, '_catalogue_store', side_effect=AssertionError('no native catalogue reads')),
        ):
            return asyncio.run(read_control())

    def check_workbook(self, row, attempt, workbook, package):
        """Check the exact attempt cell in both standalone and embedded workbooks."""
        with ZipFile(BytesIO(package)) as archive:
            self.assertIsNone(archive.testzip())
            archived = archive.read('supplier-research-summary.xlsx')
        for raw in (workbook, archived):
            book = load_workbook(BytesIO(raw), read_only=True, data_only=True)
            try:
                matching = [
                    values for values in book['Журнал источников'].values
                    if values[0] == row['number'] and values[5] == attempt['catalogue_attempt_id']
                ]
                cell_row, = matching
                self.assertEqual(cell_row[9], attempt['reason'])
            finally:
                book.close()

    @staticmethod
    def write_evidence(public, checkpoint, workbook, package):
        """Retain synthetic receipts only when the guarded harness requests an output directory."""
        output = os.environ.get('TASK0519_DEFER_EVIDENCE')
        if not output:
            return
        directory = Path(output)
        (directory / 'cold-public.json').write_text(json.dumps(public, ensure_ascii=False, indent=2))
        (directory / 'checkpoint.json').write_text(json.dumps(checkpoint, ensure_ascii=False, indent=2))
        (directory / 'supplier-research-summary.xlsx').write_bytes(workbook)
        (directory / 'supplier-research-package.zip').write_bytes(package)
