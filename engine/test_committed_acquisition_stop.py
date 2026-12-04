"""Reproduce the live runner's freeze boundary with disposable stores and fake HTTP."""
from contextlib import contextmanager
from io import BytesIO
import json
from pathlib import Path
import time
from threading import Event
from unittest import TestCase
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

from fastapi.testclient import TestClient
from httpx import Response
from openpyxl import load_workbook

from engine import app, cloudru
from engine.region_policy import region_notice, region_status
from engine.runner_control import RunnerControl
from engine.runner_executor import DirectControl, NativeResearchRunner
from engine.search import acquisition_scheduler, catalogue_producer, search_engine, whitelist
from engine.search.catalogue import CatalogueStore, identity_for_position
from engine import test_catalogue_unknown as unknown_fixture
from engine import test_runner_finalization403 as finalization_fixture




class CommittedPriceStopTests(TestCase):
    """Protect the acknowledged own-price / sibling-stop window using private native fixtures."""

    def test_committed_price_before_system_stop(self):
        """Commit a price, inject a real typed 402, and read both CONTROL books cold."""
        f = finalization_fixture.RunnerFinalization403Tests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        output=f.root/"proof";output.mkdir()
        supplier_file = f.root/'approved-fixture-sites.md'
        supplier_file.write_text('| Name | URL |\n| Fixture | https://one.test |\n', encoding='utf-8')
        known = f.fixture.position
        fresh = known.model_copy(update=dict(number=8, name='Cable FRESH456', type_mark='FRESH456', unit='м'))
        failing = known.model_copy(update=dict(number=9, name='Cable STOP789', type_mark='STOP789', unit='м'))
        identity = identity_for_position(fresh)
        url = 'https://one.test/new-card'
        data = dict(acquisition_mode='catalogue_read', positions=[item.model_dump(mode='json') for item in (known, fresh, failing)])
        job = f.control.enqueue(data, 'fresh-price-stop-boundary', 'server-basic:fixture')
        self.addCleanup(app.RESEARCH_JOBS.pop,job,None)
        self.addCleanup(app._RESEARCH_INPUTS.pop,job,None)
        claim = f.control.claim('fixture-runner', f.seal)
        runner = NativeResearchRunner(f.root/'runner', DirectControl(f.control), app,
                                      clock=f.control.clock, heartbeat_seconds=10000)
        evidence = []
        has_current_price = Event()
        model_failed = Event()
        helper = unknown_fixture.CatalogueUnknownTests()
        helper.captures = []
        native_schedule = acquisition_scheduler.run_products

        def schedule(products, **kwargs):
            """Keep the original scheduler with two owners for the cross-position race."""
            return native_schedule(products, workers=2, **kwargs)

        def discovery(query, hosts, **kwargs):
            """Provide one candidate on the authorized fixture host only."""
            if 'STOP789' in query:
                self.assertTrue(has_current_price.wait(5), 'Competing discovery never observed the fixture price commit')
                try:
                    cloudru._request({'model':'offline-fixture'},10,model_kind='text_fast')
                finally:
                    model_failed.set()
                self.fail('Provider fixture did not raise 402')
            urls = [url] if 'one.test' in hosts else []
            observations = {host: dict(origin='response', window='below_limit', observed_at=time.time(),
                                  candidate_count=len(urls), candidate_urls=urls, diagnostics=[]) for host in hosts}
            return search_engine.DiscoveryURLs(urls, origin='response', window='below_limit', host_observations=observations)

        def capture(store, current_identity, position, current_url, **kwargs):
            """After real durable catalogue publication, fire the model stop before row publication."""
            self.assertFalse(evidence)
            self.assertEqual(current_identity.key, identity.key)
            self.assertEqual(current_url, url)
            observation = helper.capture(store, current_identity, position, current_url, **kwargs)
            durable = CatalogueStore(store.path).resolve_observation(identity.key, observation.observation_id)
            self.assertTrue(durable['current'])
            snapshot = app._research_store().public(job)
            self.assertFalse((snapshot['rows'][1] or {}).get('candidates'))
            evidence.append(observation.observation_id)
            has_current_price.set()
            self.assertTrue(model_failed.wait(5), 'Other position did not trigger the 402')
            return observation

        @contextmanager
        def browser():
            """Provide an inert browser at the synthetic supplier boundary."""
            yield MagicMock()

        with patch.object(whitelist, 'SUPPLIERS_FILE', supplier_file), \
             patch.object(app, '_browser_factory', browser), patch.object(app, '_catalogue_image_store', return_value=MagicMock()), \
             patch('engine.search.search_route.resolve_initial_route', return_value=(None,None)), \
             patch.object(search_engine,'search_on_sites',side_effect=discovery), \
             patch.object(catalogue_producer,'capture_and_publish',side_effect=capture), \
             patch.object(acquisition_scheduler,'run_products',side_effect=schedule), \
             patch.object(cloudru.settings,'cloudru_api_key','offline-only'), \
             patch.object(cloudru,'provider_post',return_value=Response(402)) as provider:
            self.assertEqual(region_status({'url': url, 'region_status':'unknown'}), 'confirmed')
            ack = runner.execute(claim, f.seal)
            self.assertEqual(ack['state'], 'error')
            provider.assert_called_once()
            self.assertEqual(len(evidence),1)
            durable = CatalogueStore(f.fixture.store.path)
            self.assertTrue(durable.resolve_observation(identity.key, evidence[0])['current'])
            expected_row = app._catalogue_known_row(fresh,store=durable)
            self.assertTrue(any(row['url'] == url and row['price_with_vat'] == 150 for row in expected_row['candidates']))
            cold = RunnerControl(f.root/'control',f.seal,clock=f.control.clock)
            with patch.object(app,'_remote_control',return_value=True), patch.object(app,'_runner_store',return_value=cold), TestClient(app.app) as http:
                reply=http.get('/research/'+job)
                self.assertEqual(reply.status_code,200)
                terminal=reply.json()
                self.assertEqual(terminal['first_stop']['code'],'llm_insufficient_balance')
                files={}
                for item in terminal['downloads']:
                    response=http.get(item['url'])
                    self.assertEqual(response.status_code,200)
                    files[item['name']]=response.content
            name='supplier-research-summary.xlsx'
            zipname='supplier-research-package.zip'
            self.assertTrue({name,zipname} <= files.keys())
            for filename in (name,zipname):
                (output/('concurrent-'+filename)).write_bytes(files[filename])
            with ZipFile(BytesIO(files[zipname])) as bundle:
                self.assertIsNone(bundle.testzip())
                embedded=bundle.read(name)
            present=[]
            for raw in (files[name],embedded):
                workbook=load_workbook(BytesIO(raw),read_only=True,data_only=True)
                try:
                    self.assertEqual(workbook['Состояние сбора']['A2'].value,'Сбор прерван')
                    self.assertEqual(workbook['Состояние сбора']['B2'].value,terminal['first_stop']['reason'])
                    rows=list(workbook['Предложения'].values)
                    self.assertTrue(any('https://one.test/card' in row for row in rows))
                    recovered=[row for row in rows if url in row and 150 in row]
                    self.assertEqual(len(recovered),1)
                    self.assertEqual(recovered[0][11:13],('м',150))
                    # Frozen raw facts do not acquire estimate-price authority.
                    self.assertIsNone(recovered[0][6])
                    self.assertEqual(recovered[0][16],'Нет')
                    present.append(bool(recovered))
                finally:
                    workbook.close()
        result=dict(commit='ca351b5a1e65ac0c24d5acc32a5bb987d0d68432',
                    trigger='two_workers_other_position_stops_between_commit_and_operation_return',
                    catalogue_current_price=150, control_first_stop=terminal['first_stop']['code'],
                    control_row_has_new_price=any(row.get('url')==url for row in (terminal['rows'][1] or {}).get('candidates',[])),
                    xlsx_has_new_price=present[0], zip_has_new_price=present[1],
                    fixture_supplier_list_authorized=True)
        (output/'concurrent-result.json').write_text(json.dumps(result,indent=2,ensure_ascii=False)+'\n')
        self.assertEqual(present,[True,True],str(result))


class CommittedSourceCardinalityTests(TestCase):
    """Regress native same-card replacement and several immutable prices per mutable host check."""

    def setUp(self):
        """Own one private acquisition with real journal/appends and a shared stop guard."""
        import uuid
        from engine.llm import LLMRequestGuard
        from engine.schemas import PositionIn
        from engine.search.committed_acquisition import CommittedAcquisition
        self.fixture=unknown_fixture.CatalogueUnknownTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.position=PositionIn(number=1,name='Cable',type_mark='FRESH456',unit='м',qty=1)
        self.identity=identity_for_position(self.position);self.job='123456abcdef'
        self.admission=self.fixture.store.acquire_unknown(self.identity,self.fixture.hosts,owner=self.job)
        self.guard=LLMRequestGuard(diagnostic_job_id=self.job)
        self.collector=CommittedAcquisition(self.guard,self.job)

    def append_owned(self,url):
        """Reserve and durably append one exact same-job card before the global latch."""
        import uuid
        operation=dict(product_id=self.identity.key,host='s0.test',url=url,operation_id=uuid.uuid4().hex)
        self.fixture.store.card_operation(**operation,acquisition=self.admission,
            evidence={'job_id':self.job,'generation':self.admission.generation})
        with self.collector.capture(self.fixture.store,self.admission,operation):
            return self.fixture.capture(self.fixture.store,self.identity,self.position.to_result().position,url,
                browser=None,image_store=None,acquisition=self.admission,supplier_host='s0.test',
                observation_id=operation['operation_id'])

    def recover(self,prior):
        """Use a cold native catalogue and existing eligibility projection, never a synthetic row."""
        store=CatalogueStore(self.fixture.store.path)
        return self.collector.rows(store,[self.position],[prior],app._catalogue_known_row,self.fixture.hosts)

    def test_own_same_card_replaces_published_old_ref(self):
        """A historical same-card ref may be replaced by exactly our proven current native ID."""
        old=self.fixture.capture(self.fixture.store,self.identity,self.position.to_result().position,
            'https://s0.test/card',browser=None,image_store=None,acquisition=self.admission,supplier_host='s0.test')
        prior=app._catalogue_known_row(self.position,store=self.fixture.store,hosts=self.fixture.hosts)
        self.assertIn(old.observation_id,{o['catalogue_ref']['observation_id'] for o in prior['candidates']})
        new=self.append_owned('https://s0.test/card')
        self.guard.reject(RuntimeError('fixture global latch'))
        recovered=self.recover(prior)[0]
        ids={o['catalogue_ref']['observation_id'] for o in recovered['candidates']}
        self.assertIn(new.observation_id,ids)
        self.assertNotIn(old.observation_id,ids)
        self.assertFalse(CatalogueStore(self.fixture.store.path).resolve_observation(self.identity.key,old.observation_id)['current'])

    def test_two_owned_urls_survive_mutable_host_coverage(self):
        """Both proven current prices survive; a same-ID later check cannot replace published warnings."""
        prior=app._catalogue_known_row(self.position,store=self.fixture.store,hosts=self.fixture.hosts)
        published=next(check for check in prior['source_checks'] if check['host']=='s0.test')
        published['reason']='Previously published warning'
        prior['diagnostics']=[{'code':'fixture','reason':'Previously published warning'}]
        first=self.append_owned('https://s0.test/card-a')
        second=self.append_owned('https://s0.test/card-b')
        self.assertEqual(self.fixture.store.lookup(self.identity)['coverage']['s0.test']['observation_id'],second.observation_id)
        self.fixture.store.publish_coverage(self.identity.key,'s0.test',status='review',observed_at=second.observed_at,
            reason='Later mutable coverage',observation_id=second.observation_id,
            diagnostics=[{'code':'captcha','reason':'Later foreign check'}])
        self.guard.reject(RuntimeError('fixture global latch'))
        recovered=self.recover(prior)[0]
        self.assertEqual({o['catalogue_ref']['observation_id'] for o in recovered['candidates']},
                         {first.observation_id,second.observation_id})
        self.assertEqual(next(check for check in recovered['source_checks'] if check['host']=='s0.test'),published)
        self.assertEqual(recovered['diagnostics'],prior['diagnostics'])
        self.assertNotIn('Later foreign check',str(recovered['source_checks']))
