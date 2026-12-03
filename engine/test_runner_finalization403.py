"""Real native saved-catalogue entry + builders/ACK under synthetic time boundaries."""
import json,sqlite3,tempfile,time,unittest
from io import BytesIO
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile
from .runner_control import RunnerControl
from .runner_executor import NativeResearchRunner,DirectControl,RunnerExecutionError,RESEARCH_FINALIZATION_SECONDS,RESEARCH_MIN_WORK_SECONDS
from .runner_protocol import digest

class RunnerFinalization403Tests(unittest.TestCase):
 def setUp(self):
  from . import app
  from .test_estimator_approval375 import EstimatorApproval375Tests
  from .search.acquisition_source_intent import components
  self.native=app;self.fixture=EstimatorApproval375Tests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups);self.fixture.confirm()
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name);self.now=[time.time()]
  self.seal=digest(components(Path(__file__).parent));self.control=RunnerControl(self.root/'control',self.seal,clock=lambda:self.now[0],lease_seconds=1800)
  with self.control.lifecycle_fence('de4fbff1-83ab-449b-8b35-b3dbcc3816db','start','synthetic-start')as grant:
   grant.publish_intent('synthetic-intent');self.control.reconcile_lifecycle(grant,'running')
  for obj,key,value in [(app,'RESEARCH_JOB_DIR',self.root/'native'),(app,'CACHE_DIR',self.fixture.cache)]:
   p=patch.object(obj,key,value);p.start();self.addCleanup(p.stop)
  for key in ['_browser_factory','_launch_research_job']:
   p=patch.object(app,key,side_effect=AssertionError('no_unowned_transport_or_thread'));p.start();self.addCleanup(p.stop)
  self.addCleanup(lambda:app._research_store().close())
 def setup_job(self,seconds=1800,client=None):
  req={'positions':[self.fixture.position.model_dump(mode='json')],'acquisition_mode':'catalogue_read'}
  job=self.control.enqueue(req,'finalization_fixture_123456789','server-basic:fixture',work_seconds=seconds)
  claim=self.control.claim('fixture-runner',self.seal)
  runner=NativeResearchRunner(self.root/'runner',client or DirectControl(self.control),self.native,clock=lambda:self.now[0],heartbeat_seconds=10000)
  return job,claim,runner
 def downloads(self,job):return self.control.public(job)['downloads']
 def test_normal_native_calculation_and_native_report_ack(self):
  job,claim,runner=self.setup_job()
  with patch.object(self.native,'_run_research_job',wraps=self.native._run_research_job)as call:runner.execute(claim,self.seal);self.assertEqual(call.call_count,1)
  p=self.control.public(job);self.assertEqual(p['dispatch_state'],'done');self.assertTrue({'supplier-research-summary.xlsx','supplier-research-package.zip'}<={e['name']for e in p['downloads']});self.assertFalse(p.get('partial',False))
  cold=RunnerControl(self.root/'control',self.seal,clock=lambda:self.now[0])
  for e in cold.public(job)['downloads']:self.assertEqual(cold.artifact(job,e['sha256'])[0].stat().st_size,e['bytes'])
 def test_reserve_cooperatively_stops_native_and_publishes_cancelled_partial(self):
  from .search.session import bounded_timeout,SearchBudgetExceeded,research_deadline
  job,claim,runner=self.setup_job();original=self.native._run_research_job;seen=[]
  def elapsed(j):
   seen.append(research_deadline());self.now[0]=claim['deadline']-RESEARCH_FINALIZATION_SECONDS
   with self.assertRaises(SearchBudgetExceeded):bounded_timeout(1)
   original(j)
  with patch.object(self.native,'_run_research_job',side_effect=elapsed)as call:runner.execute(claim,self.seal);self.assertEqual(call.call_count,1)
  p=self.control.public(job);self.assertEqual(p['dispatch_state'],'cancelled');self.assertTrue(p['partial']);self.assertFalse(p['business_complete']);self.assertEqual(p['finalization_reason'],'research_time_reserved');self.assertTrue({'supplier-research-summary.xlsx','supplier-research-package.zip'}<={e['name']for e in p['downloads']})
  self.assertEqual(claim['deadline'],self.now[0]+RESEARCH_FINALIZATION_SECONDS);self.assertLess(seen[0],time.monotonic()+1800)
  with sqlite3.connect(runner.path)as db:self.assertEqual(db.execute('SELECT state FROM executions WHERE job=?',(job,)).fetchone()[0],'acknowledged')
 def run_timer_limited_research(self, job, claim, runner, *, with_navigation=False):
  """Run native calculation at its simulated deadline, optionally saving earlier navigation."""
  from .search.session import bounded_timeout, SearchBudgetExceeded
  original = self.native._run_research_job

  def at_limit(job_id):
   """Reach the export reserve and let native cancellation save its snapshot."""
   if with_navigation:
    from .telemetry import record_stage
    with self.native._catalogue_operation_metrics(job_id, 0, lambda: None):
     record_stage('navigation', 1.25)
     record_stage('navigation', .75, ok=False)
   self.now[0] = claim['deadline'] - RESEARCH_FINALIZATION_SECONDS
   with self.assertRaises(SearchBudgetExceeded):
    bounded_timeout(1)
   return original(job_id)

  with patch.object(self.native, '_run_research_job', side_effect=at_limit) as native_call:
   result = runner.execute(claim, self.seal)
  native_call.assert_called_once_with(job)
  return result

 def test_timer_stop_uses_saved_raw_export_and_labels_both_reports(self):
  """Keep source price, review status and navigation without reopening current catalogue authority."""
  from openpyxl import load_workbook
  job, claim, runner = self.setup_job()
  with patch.object(self.native, '_catalogue_export_snapshot', wraps=self.native._catalogue_export_snapshot) as export, \
       patch.object(self.native, '_catalogue_image_store', side_effect=AssertionError('unexpected_s3')) as images:
   result = self.run_timer_limited_research(job, claim, runner, with_navigation=True)
  self.assertEqual(result['state'], 'cancelled')
  export.assert_not_called()
  images.assert_not_called()
  state = self.control.public(job)
  self.assertEqual(state['finalization_reason'], 'research_time_reserved')
  self.assertTrue(state['partial'])
  self.assertFalse(state['business_complete'])
  artifacts = {entry['name']: self.control.artifact(job, entry['sha256'])[0].read_bytes()
               for entry in state['downloads']}
  self.assertEqual(set(artifacts), {'supplier-research-summary.xlsx', 'supplier-research-package.zip'})
  with ZipFile(BytesIO(artifacts['supplier-research-package.zip'])) as package:
   self.assertIsNone(package.testzip())
   packed = package.read('supplier-research-summary.xlsx')
  for raw in (artifacts['supplier-research-summary.xlsx'], packed):
   book = load_workbook(BytesIO(raw), read_only=True)
   try:
    self.assertEqual(book['Состояние сбора']['A2'].value, 'Сбор прерван')
    self.assertIn('Лимит времени сбора', book['Состояние сбора']['B2'].value)
    self.assertEqual(list(book['Время открытия карточек'].values)[1],
                     (self.fixture.position.number, 2, 2, 1))
    quote, = [row for row in list(book['Предложения'].values)[1:]
              if row[12] == 100 and row[11] == 'уп']
    self.assertEqual((quote[6], quote[16], quote[19]),
                     (None, 'Нет', 'Основание не перепроверено'))
   finally:
    book.close()

 def run_native_deadline_order(self, *, advance, native_cutoff=None, before_scheduler=None, after_native=None):
  """Exercise the real missing-data path with synthetic clock steps at the scheduler and final snapshot."""
  from . import runner_executor
  from .search import acquisition_scheduler
  from .search.catalogue import identity_for_position
  from .telemetry import record_stage

  open_position = self.fixture.position.model_copy(update={
      'number': self.fixture.position.number + 1, 'name': 'Другое изделие', 'type_mark': 'XYZ456',
  })
  req = {'positions': [position.model_dump(mode='json') for position in (self.fixture.position, open_position)],
         'acquisition_mode': 'missing_data'}
  job = self.control.enqueue(req, 'native_deadline_fixture_12345678', 'server-basic:fixture')
  claim = self.control.claim('fixture-runner', self.seal)
  work_deadline = claim['deadline'] - RESEARCH_FINALIZATION_SECONDS
  wall_origin, monotonic_origin = self.now[0], time.monotonic()

  def wall_now():
   """Return the fixed test clock shared by runner work and dispatch authority."""
   return self.now[0]

  def monotonic_now():
   """Advance the native budget by the same amount as the runner clock."""
   return monotonic_origin + (wall_now() - wall_origin)

  runner = NativeResearchRunner(self.root/'runner', DirectControl(self.control), self.native,
                                clock=wall_now, heartbeat_seconds=10000)
  clock = SimpleNamespace(time=wall_now, monotonic=monotonic_now)
  schedule = acquisition_scheduler.run_products
  acquire = self.native._run_research_job

  def at_scheduler(products, **kwargs):
   """Preserve an earlier navigation metric and move time before the real scheduler's lease check."""
   self.assertEqual(tuple(products), (identity_for_position(open_position).key,))
   with self.native._catalogue_operation_metrics(job, 0, Mock()):
    record_stage('navigation', 1.25)
    record_stage('navigation', .75, ok=False)
   if before_scheduler is not None:
    before_scheduler(job, claim, runner)
   self.now[0] = work_deadline + advance
   return schedule(products, **kwargs)

  def at_native_entry(job_id):
   """Run native acquisition with an optional shorter original budget and a delayed runner read."""
   if native_cutoff is not None:
    self.native.RESEARCH_JOBS[job_id]['catalogue_original_deadline'] = work_deadline + native_cutoff
   acquire(job_id)
   if after_native is not None:
    after_native(job_id, work_deadline)

  with patch.object(self.native, 'time', clock), patch.object(runner_executor, 'time', clock), \
       patch.object(self.native, '_catalogue_missing_required', return_value=False), \
       patch.object(acquisition_scheduler, 'run_products', side_effect=at_scheduler) as scheduler, \
       patch.object(self.native, '_run_research_job', side_effect=at_native_entry) as native_run:
   result = runner.execute(claim, self.seal)
  native_run.assert_called_once_with(job)
  self.assertEqual(scheduler.call_count, 1)
  return job, result

 def test_native_global_deadline_before_heartbeat_exports_saved_partial_reports(self):
  """The direct catalogue lease cutoff must use the existing reserve and publish both real books."""
  from openpyxl import load_workbook

  with patch.object(self.native, '_catalogue_export_snapshot', wraps=self.native._catalogue_export_snapshot) as export:
   job, result = self.run_native_deadline_order(advance=.014)
  state = self.control.public(job)
  self.assertEqual(state['control_failure_diagnostic']['error_class'], 'SearchBudgetExceeded')
  self.assertAlmostEqual(state['control_failure_diagnostic']['global_remaining_seconds'], -.014, places=4)
  self.assertTrue(any(frame['function'] == 'lease_control'
                      for frame in state['control_failure_diagnostic']['frames']))
  self.assertEqual((result['state'], state.get('finalization_reason'), len(state['downloads'])),
                   ('cancelled', 'research_time_reserved', 2))
  self.assertTrue(state['partial'])
  self.assertFalse(state['business_complete'])
  self.assertFalse(state['cancel_requested'])
  export.assert_not_called()
  artifacts = {entry['name']: self.control.artifact(job, entry['sha256'])[0].read_bytes()
               for entry in state['downloads']}
  self.assertEqual(set(artifacts), {'supplier-research-summary.xlsx', 'supplier-research-package.zip'})
  with ZipFile(BytesIO(artifacts['supplier-research-package.zip'])) as package:
   self.assertIsNone(package.testzip())
   packed = package.read('supplier-research-summary.xlsx')
  for raw in (artifacts['supplier-research-summary.xlsx'], packed):
   book = load_workbook(BytesIO(raw), read_only=True)
   try:
    self.assertIn('Лимит времени сбора', book['Состояние сбора']['B2'].value)
    self.assertEqual(list(book['Время открытия карточек'].values)[1],
                     (self.fixture.position.number, 2, 2, 1))
    self.assertTrue(any(row[12] == 100 and row[11] == 'уп' and 'https://one.test/card' in row
                        for row in list(book['Предложения'].values)[1:]))
   finally:
    book.close()

 def test_earlier_native_deadline_is_not_promoted_by_late_snapshot_read(self):
  """A genuine expiry of a shorter acquisition budget is not the runner's work deadline."""
  def read_late(job_id, work_deadline):
   """Reach the export reserve after native acquisition has already failed."""
   self.assertEqual(self.native.RESEARCH_JOBS[job_id]['status'], 'error')
   self.now[0] = work_deadline + 1

  with patch.object(self.native, '_catalogue_export_snapshot') as export:
   job, result = self.run_native_deadline_order(advance=-59, native_cutoff=-60, after_native=read_late)
  export.assert_not_called()
  state = self.control.public(job)
  self.assertEqual(result['state'], 'error')
  self.assertIsNone(state.get('finalization_reason'))
  self.assertTrue(state['report_unavailable'])
  self.assertEqual(state['downloads'], [])

 def test_external_cancel_before_native_deadline_prevents_export(self):
  """An unseen control cancellation still wins when the native deadline requests export."""
  def cancel(job, claim, runner):
   """Cancel on CONTROL while the runner is between heartbeats."""
   self.control.cancel(job)

  with patch.object(self.native, '_catalogue_export_snapshot') as export:
   job, result = self.run_native_deadline_order(advance=.014, before_scheduler=cancel)
  export.assert_not_called()
  self.assertEqual(result['state'], 'cancelled')
  self.assertTrue(self.control.public(job)['cancel_requested'])
  self.assertEqual(self.downloads(job), [])

 def test_hard_deadline_prevents_export_on_same_native_path(self):
  """Expiry of the claim itself fails closed even through the direct catalogue deadline branch."""
  jobs = []

  def remember(job, claim, runner):
   """Keep the job ID to inspect CONTROL after the expected runner exception."""
   jobs.append(job)

  with patch.object(self.native, '_catalogue_export_snapshot') as export, \
       self.assertRaisesRegex(RunnerExecutionError, 'runner_lease_lost'):
   self.run_native_deadline_order(advance=RESEARCH_FINALIZATION_SECONDS, before_scheduler=remember)
  export.assert_not_called()
  job, = jobs
  self.assertEqual(self.control.public(job)['dispatch_state'], 'uncertain')
  self.assertEqual(self.downloads(job), [])

 def test_unacknowledged_deadline_checkpoint_never_builds_or_retries(self):
  """A lost reply after saving the cutoff checkpoint must not authorize reports or replay."""
  checkpoint_jobs = []

  def lose_reply(job, claim, runner):
   """Persist the first cutoff checkpoint, then simulate disappearance of its reply."""
   action = runner.client.action

   def lose_checkpoint(job_id, operation, *args, **kwargs):
    """Forward real control actions, withholding only the cutoff checkpoint acknowledgment."""
    result = action(job_id, operation, *args, **kwargs)
    if operation == 'checkpoint':
     checkpoint_jobs.append(job_id)
     raise TimeoutError('fixture lost checkpoint reply')
    return result

   override = patch.object(runner.client, 'action', side_effect=lose_checkpoint)
   override.start()
   self.addCleanup(override.stop)

  with patch.object(self.native, '_catalogue_export_snapshot') as export, self.assertRaises(TimeoutError):
   self.run_native_deadline_order(advance=.014, before_scheduler=lose_reply)
  export.assert_not_called()
  job, = checkpoint_jobs
  state = self.control.public(job)
  self.assertEqual(state['finalization_reason'], 'research_time_reserved')
  self.assertTrue(state['rows'][0]['candidates'])
  self.assertEqual(state['downloads'], [])
  self.assertIsNone(self.control.claim('fixture-runner', self.seal))

 def test_timer_stop_export_failure_publishes_saved_rows_and_cause(self):
  """A known local export error must not discard prices or renew the claim."""
  job, claim, runner = self.setup_job()
  with patch('engine.builders.research_package.build_research_package', side_effect=OSError('fixture')):
   result = self.run_timer_limited_research(job, claim, runner)
  self.assertEqual(result['state'], 'cancelled')
  state = self.control.public(job)
  self.assertEqual(state['dispatch_state'], 'cancelled')
  self.assertEqual(state['finalization_reason'], 'research_time_reserved')
  self.assertEqual(state['partial_report_failure']['phase'], 'report_build')
  self.assertTrue(state['report_unavailable'])
  self.assertTrue(state['rows'][0]['candidates'])
  self.assertEqual(state['downloads'], [])

 def test_timer_stop_retains_checkpoint_if_export_uses_hard_deadline(self):
  """A stalled export cannot erase the CONTROL checkpoint or restore ownership."""
  job, claim, runner = self.setup_job()

  def late_package(*args, **kwargs):
   """Expire the claim after confirming the publishable prices are durable."""
   before = self.control.public(job)
   self.assertEqual(before['finalization_reason'], 'research_time_reserved')
   self.assertTrue(before['rows'][0]['candidates'])
   self.now[0] = claim['deadline'] + 1
   raise OSError('simulated hard deadline')

  with patch('engine.builders.research_package.build_research_package', side_effect=late_package):
   with self.assertRaises(OSError):
    self.run_timer_limited_research(job, claim, runner)
  state = self.control.public(job)
  self.assertEqual(state['dispatch_state'], 'uncertain')
  self.assertEqual(state['finalization_reason'], 'research_time_reserved')
  self.assertTrue(state['rows'][0]['candidates'])
  self.assertEqual(state['downloads'], [])
  self.assertIsNone(self.control.claim('fixture-runner', self.seal))

 def test_timer_checkpoint_serializes_inflight_heartbeat_and_preserves_reason(self):
  """A pre-freeze heartbeat cannot overwrite the annotated cutoff checkpoint."""
  import threading
  from .builders import research_package as reports
  from .search.session import bounded_timeout, SearchBudgetExceeded

  job, claim, runner = self.setup_job()
  runner.heartbeat_seconds = 0.01
  main_thread = threading.current_thread()
  initial_checkpoint = threading.Event()
  native_returned = threading.Event()
  freeze_read = threading.Event()
  fresh_heartbeat = threading.Event()
  published = []
  native_research = self.native._run_research_job
  store = self.native._research_store()
  read_snapshot = store.public
  action = runner.client.action
  build_package = reports.build_research_package

  def at_limit(job_id):
   """Wait for an old checkpoint, then finish native research under the reserve."""
   self.assertTrue(initial_checkpoint.wait(4))
   self.now[0] = claim['deadline'] - RESEARCH_FINALIZATION_SECONDS
   with self.assertRaises(SearchBudgetExceeded):
    bounded_timeout(1)
   native_research(job_id)
   native_returned.set()

  def read_public(job_id):
   """Release the old heartbeat as the main thread reads its final snapshot."""
   snapshot = read_snapshot(job_id)
   if threading.current_thread() is main_thread and native_returned.is_set():
    freeze_read.set()
   return snapshot

  def control_rpc(job_id, operation, token, fence, **fields):
   """Hold one stale RPC in flight and observe the later frozen checkpoint."""
   is_heartbeat = threading.current_thread() is not main_thread
   if operation != 'checkpoint':
    return action(job_id, operation, token, fence, **fields)
   if is_heartbeat and not initial_checkpoint.is_set():
    initial_checkpoint.set()
    self.assertTrue(freeze_read.wait(4))
   result = action(job_id, operation, token, fence, **fields)
   reason = fields['public_snapshot'].get('finalization_reason')
   published.append((is_heartbeat, reason))
   if is_heartbeat and reason == 'research_time_reserved':
    fresh_heartbeat.set()
   return result

  def wait_for_checkpoint(*args, **kwargs):
   """Let a later heartbeat finish while the real export is still in progress."""
   self.assertTrue(fresh_heartbeat.wait(4))
   return build_package(*args, **kwargs)

  with patch.object(self.native, '_run_research_job', side_effect=at_limit), \
       patch.object(store, 'public', side_effect=read_public), \
       patch.object(runner.client, 'action', side_effect=control_rpc), \
       patch.object(reports, 'build_research_package', side_effect=wait_for_checkpoint):
   result = runner.execute(claim, self.seal)
  self.assertEqual(result['state'], 'cancelled')
  self.assertEqual(published[0], (True, None))
  marker = published.index((False, 'research_time_reserved'))
  self.assertIn((True, 'research_time_reserved'), published[marker + 1:])
  self.assertTrue(all(reason == 'research_time_reserved' for _, reason in published[marker:]))
  self.assertEqual(self.control.public(job)['finalization_reason'], 'research_time_reserved')

 def save_with_model_stop(self, save_job, job, **kwargs):
  """Inject the DNS failure at the fixture's first terminal save."""
  from .llm import LLMUnavailable
  from .provider_transport import ProviderAttempt
  snapshot = self.native.RESEARCH_JOBS[job]
  if snapshot['status'] != 'done':
   return save_job(job, **kwargs)
  failure = LLMUnavailable('API модели: конфигурация соединения не подтверждена')
  failure.provider_attempts = (ProviderAttempt(
      'offline-dns', 'cloudru', 1, 'tcp_connect', 'error', 'ConnectError',
      self.now[0], 4.0, False, False, self.now[0] - 4.0,
      transport_category='dns', transport_errno=-2, transport_http_status=None,
  ),)
  snapshot.update(status='error', error_code='llm_unavailable',
                  error=str(failure), first_stop=failure.diagnostic())
  return save_job(job, **kwargs)

 def save_with_cloudru_404(self, save_job, job, **kwargs):
  """Persist the genuine provider diagnostic at the fixture's native terminal boundary."""
  from . import cloudru, llm
  snapshot = self.native.RESEARCH_JOBS[job]
  if snapshot['status'] == 'done':
   with self.assertRaises(llm.LLMUnavailable) as caught:
    cloudru._request({'model': 'offline-fixture'}, 10, model_kind='text_fast',
                     compatible_models='deepseek-ai/DeepSeek-V4-Pro')
   failure = caught.exception
   self.assertEqual(failure.http_status, 404)
   snapshot.update(status='error', error_code='llm_unavailable',
                   error=str(failure), first_stop=failure.diagnostic())
  return save_job(job, **kwargs)

 def test_model_404_uses_saved_prices_despite_over_limit_screenshot_candidates(self):
  """Publish the raw report pair from a frozen terminal result even with excess local images."""
  from httpx import Response
  from openpyxl import load_workbook
  from . import cloudru
  from .runner_protocol import MAX_MEMBERS
  job, claim, runner = self.setup_job()
  store = self.native._research_store()
  original_public = store.public
  screenshot_refs = []
  for index in range(MAX_MEMBERS + 1):
   name = f'interrupted-proof-{index}.png'
   (self.native.CACHE_DIR / name).write_bytes(b'disposable attachment fixture')
   screenshot_refs.append({'screenshot_product': name})

  def with_old_screenshots(job_id):
   """Simulate irrelevant cached attachment references on the persisted terminal snapshot."""
   snapshot = original_public(job_id)
   if snapshot.get('status') == 'error':
    snapshot['fixture_cached_evidence'] = screenshot_refs
   return snapshot

  original_run = self.native._run_research_job

  def run_with_saved_timing(job_id):
   """Persist representative page work time alongside the native saved price."""
   from .telemetry import record_stage
   # No external control heartbeat is needed for this fixture's synthetic timings.
   with self.native._catalogue_operation_metrics(job_id, 0, lambda: None):
    record_stage('navigation', 1.25)
    record_stage('navigation', .75, ok=False)
   return original_run(job_id)

  save_stop = partial(self.save_with_cloudru_404, self.native._save_research_job)
  with patch.object(cloudru.settings, 'cloudru_api_key', 'offline-only'), \
       patch.object(cloudru, 'provider_post', return_value=Response(404)) as post, \
       patch.object(self.native, '_run_research_job', side_effect=run_with_saved_timing) as native_run, \
       patch.object(self.native, '_save_research_job', side_effect=save_stop), \
       patch.object(store, 'public', side_effect=with_old_screenshots), \
       patch.object(self.native, '_catalogue_export_snapshot', wraps=self.native._catalogue_export_snapshot) as export, \
       patch.object(self.native, '_catalogue_image_store', side_effect=AssertionError('unexpected_s3')) as images:
   ack = runner.execute(claim, self.seal)
   post.assert_called_once()
   native_run.assert_called_once_with(job)
   images.assert_not_called()

  self.assertEqual(ack['state'], 'error')
  # The cold reader shares the settled test clock, without using the runner object.
  cold = RunnerControl(self.root/'control', self.seal, clock=lambda: self.now[0])
  state = cold.public(job)
  self.assertTrue(state['partial'])
  self.assertFalse(state['business_complete'])
  self.assertEqual(state['first_stop']['http_status'], 404)
  self.assertEqual(state['finalization_reason'], 'llm_unavailable')
  artifacts = {entry['name']: cold.artifact(job, entry['sha256'])[0].read_bytes()
               for entry in state['downloads']}
  self.assertEqual(set(artifacts), {'supplier-research-summary.xlsx', 'supplier-research-package.zip'})
  self.assertEqual(export.call_count, 0)
  with ZipFile(BytesIO(artifacts['supplier-research-package.zip'])) as package:
   self.assertIsNone(package.testzip())
   self.assertEqual(set(package.namelist()), {'supplier-research-summary.xlsx', 'README.txt'})
   packed = package.read('supplier-research-summary.xlsx')
  self.assertEqual(packed, artifacts['supplier-research-summary.xlsx'])
  for raw in (artifacts['supplier-research-summary.xlsx'], packed):
   workbook = load_workbook(BytesIO(raw), read_only=True)
   try:
    self.assertEqual(workbook['Состояние сбора']['A2'].value, 'Сбор прерван')
    self.assertIn('HTTP 404', workbook['Состояние сбора']['B2'].value)
    position = self.fixture.position.number
    self.assertEqual(list(workbook['Время открытия карточек'].values)[1], (position, 2, 2, 1))
    quote, = [row for row in list(workbook['Предложения'].values)[1:]
              if row[12] == 100 and row[11] == 'уп']
    self.assertEqual((quote[0], quote[6], quote[16], quote[19]),
                     (position, None, 'Нет', 'Основание не перепроверено'))
    self.assertTrue(quote[8])
    self.assertTrue(quote[24].endswith(' UTC'))
   finally:
    workbook.close()

 def run_native_model_account_refusal(self, status, *, before_complete=None, lose_ack=False):
  """Inject a model HTTP reply inside scheduled native acquisition and retain the real stop receipt."""
  from httpx import Response
  from . import cloudru
  from .llm import LLMAccountError
  from .search import acquisition_scheduler, catalogue_producer, search_engine
  from .search.catalogue import identity_for_position

  unknown = [self.fixture.position.model_copy(update={
      'number': self.fixture.position.number + offset,
      'name': f'Другое изделие {offset}', 'type_mark': f'{mark}{status}',
  }) for offset, mark in ((1, 'XYZ456'), (2, 'QWE789'))]
  payload = {'positions': [p.model_dump(mode='json') for p in (self.fixture.position, *unknown)],
             'acquisition_mode': 'catalogue_read'}
  job = self.control.enqueue(payload, f'model_account_fixture_{status}', 'server-basic:fixture')
  claim = self.control.claim('fixture-runner', self.seal)
  runner = NativeResearchRunner(self.root/'runner', DirectControl(self.control), self.native,
                                clock=self.control.clock, heartbeat_seconds=10000)
  schedule = acquisition_scheduler.run_products
  native_action = runner.client.action
  first_stop = []
  completion = []

  def schedule_fixture(products, **kwargs):
   """Use one real worker so the second product cannot have a card in flight at latch time."""
   self.assertEqual(tuple(products), tuple(identity_for_position(p).key for p in unknown))
   return schedule(products, workers=1, **kwargs)

  def refuse_model(*args, **kwargs):
   """Use the production provider adapter and guard at the scheduled operation boundary."""
   self.assertFalse(first_stop)
   snap = self.native._research_store().public(job)
   self.assertTrue(snap['rows'][0]['candidates'])
   try:
    cloudru._request({'model': 'offline-fixture'}, 10, model_kind='text_fast')
   except LLMAccountError as error:
    first_stop.append(error.diagnostic())
    raise
   self.fail('Model account rejection did not stop the admitted operation')

  def observe_complete(job_id, operation, *args, **kwargs):
   """Allow terminal fault injection without changing the other live-fence actions."""
   if operation != 'complete':
    return native_action(job_id, operation, *args, **kwargs)
   completion.append(job_id)
   if before_complete is not None:
    before_complete(job_id, kwargs)
   reply = native_action(job_id, operation, *args, **kwargs)
   if lose_ack:
    raise TimeoutError('fixture lost terminal reply')
   return reply

  with patch.object(cloudru.settings, 'cloudru_api_key', 'offline-only'), \
       patch.object(cloudru, 'provider_post', return_value=Response(status)) as post, \
       patch.object(acquisition_scheduler, 'run_products', side_effect=schedule_fixture), \
       patch.object(search_engine, 'search_on_sites', side_effect=refuse_model) as discovery, \
       patch.object(catalogue_producer, 'capture_and_publish') as capture, \
       patch.object(runner.client, 'action', side_effect=observe_complete), \
       patch.object(self.native, '_catalogue_export_snapshot', wraps=self.native._catalogue_export_snapshot) as export:
   if lose_ack:
    with self.assertRaises(TimeoutError):
     runner.execute(claim, self.seal)
    with self.assertRaisesRegex(RunnerExecutionError, 'runner_execution_already_attempted'):
     runner.execute(claim, self.seal)
   else:
    ack = runner.execute(claim, self.seal)
    self.assertEqual(ack['state'], 'error')
  post.assert_called_once()
  discovery.assert_called_once()
  capture.assert_not_called()
  export.assert_not_called()
  self.assertEqual(completion, [job])
  self.assertEqual(len(first_stop), 1)
  cold = RunnerControl(self.root/'control', self.seal, clock=self.control.clock)
  state = cold.public(job)
  self.assertEqual(state.get('first_stop'), first_stop[0],
                   f"Preserved CONTROL stop after publishing {len(state['downloads'])} downloads")
  self.assertEqual(state['dispatch_state'], 'error')
  self.assertTrue(state['rows'][0]['candidates'])
  return job, state, cold

 def test_confirmed_model_account_refusals_publish_both_frozen_reports(self):
  """Carry the original account cause and saved supplier price through both CONTROL downloads."""
  from openpyxl import load_workbook
  for status, code in ((401,'llm_auth_error'),(402,'llm_insufficient_balance'),(403,'llm_auth_error')):
   with self.subTest(status=status):
    job, state, cold = self.run_native_model_account_refusal(status)
    self.assertEqual(state['first_stop']['code'], code)
    self.assertEqual(state['first_stop']['http_status'], status)
    self.assertTrue(state.get('partial'))
    self.assertFalse(state['business_complete'])
    self.assertEqual(state['finalization_reason'], 'llm_unavailable')
    files = {entry['name']: cold.artifact(job, entry['sha256'])[0].read_bytes()
             for entry in state['downloads']}
    self.assertEqual(set(files), {'supplier-research-summary.xlsx','supplier-research-package.zip'})
    with ZipFile(BytesIO(files['supplier-research-package.zip'])) as package:
     self.assertIsNone(package.testzip())
     packed = package.read('supplier-research-summary.xlsx')
    self.assertEqual(packed, files['supplier-research-summary.xlsx'])
    with BytesIO(packed) as source:
     book = load_workbook(source, read_only=True)
     try:
      self.assertEqual(book['Состояние сбора']['A2'].value, 'Сбор прерван')
      self.assertEqual(book['Состояние сбора']['B2'].value, state['first_stop']['reason'])
      self.assertTrue(any(row[11:13] == ('уп',100) and 'https://one.test/card' in row
                          for row in list(book['Предложения'].values)[1:]))
     finally:
      book.close()

 def test_confirmed_model_account_report_lost_terminal_ack_is_not_replayed(self):
  """After a committed terminal response is lost, read the reports cold without calling complete again."""
  _, state, _ = self.run_native_model_account_refusal(402, lose_ack=True)
  self.assertEqual(state['first_stop']['code'], 'llm_insufficient_balance')
  self.assertEqual(len(state['downloads']), 2)

 def test_model_account_report_final_completion_rejects_late_cancel(self):
  """Cancellation after the runner's final renewal still prevents CONTROL from publishing."""
  from .runner_control import DispatchError
  jobs = []

  def cancel_after_renew(job_id, fields):
   """Cancel between the acknowledged renewal and the final transaction."""
   jobs.append(job_id)
   self.assertEqual(len(fields['manifest']), 2)
   self.control.cancel(job_id)

  with self.assertRaisesRegex(DispatchError, 'runner_cancelled'):
   self.run_native_model_account_refusal(402, before_complete=cancel_after_renew)
  job, = jobs
  state = self.control.public(job)
  self.assertTrue(state['cancel_requested'])
  self.assertEqual(state['first_stop']['code'], 'llm_insufficient_balance')
  self.assertEqual(state['downloads'], [])

 def test_model_account_report_final_completion_rejects_changed_snapshot(self):
  """Reject different terminal rows even when both artifacts are already registered."""
  from .runner_control import DispatchError
  jobs = []

  def change_terminal_snapshot(job_id, fields):
   """Alter the proposed payload while retaining the original frozen checkpoint."""
   jobs.append(job_id)
   self.assertEqual(len(fields['manifest']), 2)
   snapshot = fields['public_snapshot']
   fields['public_snapshot'] = dict(snapshot, rows=[None, *snapshot['rows'][1:]])

  with self.assertRaisesRegex(DispatchError, 'runner_model_report_checkpoint_invalid'):
   self.run_native_model_account_refusal(401, before_complete=change_terminal_snapshot)
  job, = jobs
  state = self.control.public(job)
  self.assertTrue(state['rows'][0]['candidates'])
  self.assertEqual(state['downloads'], [])

 def test_model_account_report_final_completion_requires_both_artifacts(self):
  """A registered workbook alone cannot publish an account-stop report."""
  from .runner_control import DispatchError
  jobs = []

  def omit_package(job_id, fields):
   """Submit one registered artifact under the real report marker and checkpoint."""
   jobs.append(job_id)
   workbook, package = fields['manifest']
   self.assertEqual(package['name'], 'supplier-research-package.zip')
   fields['manifest'] = [workbook]

  with self.assertRaisesRegex(DispatchError, 'runner_model_report_checkpoint_invalid'):
   self.run_native_model_account_refusal(403, before_complete=omit_package)
  job, = jobs
  self.assertEqual(self.control.public(job)['downloads'], [])

 def assert_stripped_model_report_denied(self, *, late_cancel=False, omit_package=False):
  """Protect the acknowledged model checkpoint from a terminal payload without either marker."""
  from .runner_control import DispatchError
  frozen = []

  def strip_stop_fields(job_id, fields):
   """Tamper with the candidate after final renew and capture the actual CONTROL checkpoint."""
   if late_cancel:
    self.control.cancel(job_id)
   checkpoint = self.control.public(job_id)
   self.assertEqual(checkpoint['dispatch_state'], 'started')
   self.assertEqual(checkpoint['first_stop']['code'], 'llm_insufficient_balance')
   self.assertEqual(checkpoint['finalization_reason'], 'llm_unavailable')
   self.assertTrue(checkpoint['rows'][0]['candidates'])
   self.assertEqual(checkpoint['downloads'], [])
   self.assertEqual(len(fields['manifest']), 2)
   frozen.append((job_id, checkpoint))
   proposed = dict(fields['public_snapshot'])
   del proposed['first_stop']
   del proposed['finalization_reason']
   fields['public_snapshot'] = proposed
   if omit_package:
    workbook, package = fields['manifest']
    self.assertEqual(package['name'], 'supplier-research-package.zip')
    fields['manifest'] = [workbook]

  failure = 'runner_cancelled' if late_cancel else 'runner_model_report_checkpoint_invalid'
  with self.assertRaisesRegex(DispatchError, failure):
   self.run_native_model_account_refusal(402, before_complete=strip_stop_fields)
  (job, checkpoint), = frozen
  cold = RunnerControl(self.root/'control', self.seal, clock=self.control.clock)
  self.assertEqual(cold.public(job), checkpoint)

 def test_stripped_model_report_cannot_publish_or_overwrite_frozen_checkpoint(self):
  """Removing both stop fields does not escape CONTROL checkpoint validation."""
  self.assert_stripped_model_report_denied()

 def test_stripped_model_report_cannot_publish_after_late_cancel(self):
  """A cancellation after renewal still blocks a stripped terminal report."""
  self.assert_stripped_model_report_denied(late_cancel=True)

 def test_stripped_model_report_cannot_publish_workbook_alone(self):
  """Removing ZIP as well as both stop fields cannot produce a one-file report."""
  self.assert_stripped_model_report_denied(omit_package=True)

 def test_non_global_failures_and_inconsistent_account_codes_cannot_authorize_model_report(self):
  """Operation/provider refusals and contradictory HTTP evidence cannot enter model finalization."""
  from .llm import provider_http_failure
  from .runner_protocol import model_stop_report_reason
  from .search.catalogue_xmlriver import XMLRiverDiscoveryUnavailable

  insufficient_balance = provider_http_failure(402, 'Fixture').diagnostic()
  account_refusal = provider_http_failure(403, 'Fixture').diagnostic()
  cases = (
      provider_http_failure(408, 'Fixture').diagnostic(),
      provider_http_failure(503, 'Fixture').diagnostic(),
      XMLRiverDiscoveryUnavailable('account_access', 403).diagnostic(),
      dict(insufficient_balance, http_status=403),
      dict(account_refusal, http_status=True),
      dict(account_refusal, failure_scope='operation'),
      dict(account_refusal, failure_source='search_api'),
  )
  for stop in cases:
   with self.subTest(stop=stop):
    self.assertIsNone(model_stop_report_reason(dict(status='error', first_stop=stop)))
  self.assertIsNone(model_stop_report_reason(dict(status='error', first_stop=account_refusal,
                                                 cancel_requested=True)))
  self.assertIsNone(model_stop_report_reason(dict(status='uncertain', first_stop=account_refusal)))

 def test_model_stop_at_timer_reserve_keeps_first_stop_and_frozen_report(self):
  """A model failure persisted first wins over the work timer's later reserve latch."""
  from .search.session import bounded_timeout, SearchBudgetExceeded
  job, claim, runner = self.setup_job()
  original_run = self.native._run_research_job
  save_stop = partial(self.save_with_model_stop, self.native._save_research_job)

  def finish_at_reserve(job_id):
   """Reach the timer boundary after the model diagnosis is already persisted."""
   original_run(job_id)
   self.now[0] = claim['deadline'] - RESEARCH_FINALIZATION_SECONDS
   with self.assertRaises(SearchBudgetExceeded):
    bounded_timeout(1)

  with patch.object(self.native, '_save_research_job', side_effect=save_stop), \
       patch.object(self.native, '_run_research_job', side_effect=finish_at_reserve), \
       patch.object(self.native, '_catalogue_export_snapshot', wraps=self.native._catalogue_export_snapshot) as export:
   runner.execute(claim, self.seal)
   self.assertEqual(export.call_count, 0)
  state = self.control.public(job)
  self.assertEqual(state['dispatch_state'], 'error')
  self.assertEqual(state['finalization_reason'], 'llm_unavailable')
  self.assertEqual(state['first_stop']['code'], 'llm_unavailable')
  self.assertEqual(len(state['downloads']), 2)

 def test_model_checkpoint_cancel_never_builds_reports(self):
  """Cancellation visible at the freeze acknowledgment overrides optional report delivery."""
  job, claim, runner = self.setup_job()
  action = runner.client.action
  save_stop = partial(self.save_with_model_stop, self.native._save_research_job)
  checkpoint_ids = []

  def cancel_before_save(job_id, operation, *args, **kwargs):
   """Ask the real CONTROL to cancel just before its model-stop checkpoint acknowledgment."""
   if operation == 'checkpoint':
    checkpoint_ids.append(job_id)
    self.control.cancel(job_id)
   return action(job_id, operation, *args, **kwargs)

  with patch.object(self.native, '_save_research_job', side_effect=save_stop), \
       patch.object(runner.client, 'action', side_effect=cancel_before_save), \
       patch('engine.builders.research_report_xlsx.build_research_report') as build:
   runner.execute(claim, self.seal)
   build.assert_not_called()
  self.assertEqual(checkpoint_ids, [job])
  state = self.control.public(job)
  self.assertTrue(state['cancel_requested'])
  self.assertTrue(state['rows'][0]['candidates'])
  self.assertEqual(state['first_stop']['code'], 'llm_unavailable')
  self.assertEqual(state['downloads'], [])

 def test_model_stop_cancel_at_final_renew_does_not_publish_downloads(self):
  """The final runner authority check catches cancellation after the saved report build."""
  job, claim, runner = self.setup_job()
  action = runner.client.action
  save_stop = partial(self.save_with_model_stop, self.native._save_research_job)

  def cancel_at_final_renew(job_id, operation, *args, **kwargs):
   """Report operator cancellation before terminal completion despite the earlier freeze."""
   if operation == 'renew':
    self.control.cancel(job_id)
   return action(job_id, operation, *args, **kwargs)

  with patch.object(self.native, '_save_research_job', side_effect=save_stop), \
       patch.object(runner.client, 'action', side_effect=cancel_at_final_renew):
   runner.execute(claim, self.seal)
  state = self.control.public(job)
  self.assertTrue(state['cancel_requested'])
  self.assertEqual(state['finalization_reason'], 'llm_unavailable')
  self.assertTrue(state['rows'][0]['candidates'])
  self.assertEqual(state['downloads'], [])

 def test_model_checkpoint_lost_ack_retains_rows_and_refuses_replay(self):
  """Preserve the accepted snapshot after loss of its reply, and keep the original dispatch spent."""
  job, claim, runner = self.setup_job()
  action = runner.client.action
  save_stop = partial(self.save_with_model_stop, self.native._save_research_job)
  checkpoint_ids = []

  def lose_checkpoint_reply(job_id, operation, *args, **kwargs):
   """Hide the single successful freeze receipt without changing server-side persistence."""
   reply = action(job_id, operation, *args, **kwargs)
   if operation == 'checkpoint':
    checkpoint_ids.append(job_id)
    raise TimeoutError('fixture lost model checkpoint receipt')
   return reply

  with patch.object(self.native, '_save_research_job', side_effect=save_stop), \
       patch.object(runner.client, 'action', side_effect=lose_checkpoint_reply), \
       patch('engine.builders.research_report_xlsx.build_research_report') as build:
   with self.assertRaises(TimeoutError):
    runner.execute(claim, self.seal)
   with self.assertRaisesRegex(RunnerExecutionError, 'runner_execution_already_attempted'):
    runner.execute(claim, self.seal)
   build.assert_not_called()
  self.assertEqual(checkpoint_ids, [job])
  self.assertEqual(self.control.public(job)['finalization_reason'], 'llm_unavailable')
  self.assertTrue(self.control.public(job)['rows'][0]['candidates'])
  self.assertEqual(self.downloads(job), [])

 def test_saved_prices_and_stop_reason_reach_both_reports_after_model_dns_error(self):
  """Verify both actual report files and the terminal error without any outbound requests."""
  from openpyxl import load_workbook
  job, claim, runner = self.setup_job()
  save_stop = partial(self.save_with_model_stop, self.native._save_research_job)
  with patch.object(self.native, '_run_research_job', wraps=self.native._run_research_job) as native_run, \
       patch.object(self.native, '_save_research_job', side_effect=save_stop), \
       patch('socket.getaddrinfo', side_effect=AssertionError('unexpected_dns')) as resolve, \
       patch.object(self.native, '_catalogue_image_store', side_effect=AssertionError('unexpected_s3')) as images:
   runner.execute(claim, self.seal)
   native_run.assert_called_once_with(job)
   resolve.assert_not_called()
   images.assert_not_called()
  state = self.control.public(job)
  self.assertEqual(state['dispatch_state'], 'error')
  self.assertTrue(state['partial'])
  self.assertFalse(state['business_complete'])
  self.assertEqual(state['finalization_reason'], 'llm_unavailable')
  self.assertEqual(state['first_stop']['provider_transport_attempts'][0]['transport_category'], 'dns')
  artifacts = {
      entry['name']: self.control.artifact(job, entry['sha256'])[0].read_bytes()
      for entry in state['downloads']
  }
  with ZipFile(BytesIO(artifacts['supplier-research-package.zip'])) as package:
   packaged = package.read('supplier-research-summary.xlsx')
  for raw in (artifacts['supplier-research-summary.xlsx'], packaged):
   with self.subTest(size=len(raw)):
    workbook = load_workbook(BytesIO(raw))
    interruption = workbook['Состояние сбора']
    self.assertEqual(interruption['A2'].value, 'Сбор прерван')
    self.assertIn('API модели', interruption['B2'].value)
    self.assertTrue(interruption['C2'].alignment.wrap_text)
    self.assertGreaterEqual(interruption.row_dimensions[2].height, 30)
    offers = list(workbook['Предложения'].values)
    self.assertTrue(any(row[12] == 100 and row[11] == 'уп' for row in offers[1:]))
    workbook.close()

 def test_report_failure_after_native_drain_persists_power_proof(self):
  """Real research persists results before the failed build grants idle proof."""
  job, claim, runner = self.setup_job()

  def fail_report(*args, **kwargs):
   """Keep the last real native result, then cross the simulated hard deadline."""
   snapshot = self.native._research_store().public(job)
   self.assertTrue(snapshot['rows'][0]['candidates'])
   self.control.checkpoint(job, claim['lease_token'], claim['fence'], 1, snapshot)
   self.now[0] = claim['deadline'] + 1
   self.assertEqual(self.control.power_demand()['stop_blockers'], 1)
   raise OSError('simulated report failure')

  with patch('engine.builders.research_report_xlsx.build_research_report', side_effect=fail_report):
   with self.assertRaises(OSError):
    runner.execute(claim, self.seal)
  public = self.control.public(job)
  self.assertEqual(public['dispatch_state'], 'uncertain')
  self.assertTrue(public['rows'][0]['candidates'])
  self.assertEqual(self.control.power_demand()['stop_blockers'], 0)
  self.assertIsNone(self.control.claim('fixture-runner', self.seal))

 def test_model_stop_preserves_terminal_rows_when_workbook_fails(self):
  """Publish the original failure and rows even when local report generation fails."""
  job, claim, runner = self.setup_job()
  save_stop = partial(self.save_with_model_stop, self.native._save_research_job)
  with patch.object(self.native, '_save_research_job', side_effect=save_stop), \
       patch('engine.builders.research_report_xlsx.build_research_report', side_effect=OSError('fixture')):
   runner.execute(claim, self.seal)
  state = self.control.public(job)
  self.assertEqual(state['dispatch_state'], 'error')
  self.assertEqual(state['first_stop']['code'], 'llm_unavailable')
  self.assertTrue(state['rows'][0]['candidates'])
  self.assertTrue(state['report_unavailable'])
  self.assertEqual(state['partial_report_failure']['phase'], 'report_build')
  self.assertEqual(state['downloads'], [])

 def test_offline_export_leaves_remote_only_image_unfetched(self):
  """Expose missing local evidence while keeping object storage out of the export."""
  image = {'status': 'captured', 'local_path': 'missing.png', 'bucket': 'fixture', 'key': 'missing'}
  head = {'current': {'observation_id': 'fixture-observation', 'image': image}}
  snapshot = {'products': {'fixture-product': {'heads': [head]}}}
  with patch.object(self.native, '_catalogue_image_store') as images:
   errors = self.native._catalogue_export_images(snapshot, local_only=True)
  images.assert_not_called()
  self.assertIn('fixture-observation', errors)
 def test_insufficient_budget_never_begins_native(self):
  job,claim,runner=self.setup_job(RESEARCH_FINALIZATION_SECONDS+RESEARCH_MIN_WORK_SECONDS-1)
  with patch.object(self.native,'_run_research_job')as call,self.assertRaisesRegex(RunnerExecutionError,'runner_finalization_budget_insufficient'):runner.execute(claim,self.seal)
  self.assertEqual(call.call_count,0);self.assertNotIn(job,self.native.RESEARCH_JOBS);self.assertEqual(self.downloads(job),[])
 def test_outer_deadline_still_refuses_before_builders(self):
  job,claim,runner=self.setup_job();original=self.native._run_research_job
  def elapsed(j):original(j);self.now[0]=claim['deadline']
  with patch.object(self.native,'_run_research_job',side_effect=elapsed),self.assertRaisesRegex(RunnerExecutionError,'runner_lease_lost'):runner.execute(claim,self.seal)
  self.assertEqual(self.downloads(job),[]);self.assertEqual(self.control.public(job)['dispatch_state'],'uncertain')
 def test_unsettled_native_return_never_builds_or_publishes(self):
  job,claim,runner=self.setup_job()
  with patch.object(self.native,'_run_research_job',return_value=None),self.assertRaisesRegex(RunnerExecutionError,'runner_native_unsettled'):runner.execute(claim,self.seal)
  self.assertEqual(self.downloads(job),[])
 def test_remote_cancellation_has_priority_over_reserve_and_no_publication(self):
  """An external cancellation acknowledges a cancelled job without reports."""
  job,claim,runner=self.setup_job();original=self.native._run_research_job
  def cancel(j):
   """Deliver operator cancellation before the native job finishes."""
   self.control.cancel(job);self.native.RESEARCH_JOBS[j]['cancel_requested']=True;original(j)
  with patch.object(self.native,'_run_research_job',side_effect=cancel):
   ack = runner.execute(claim,self.seal)
  self.assertEqual(ack['state'], 'cancelled')
  self.assertEqual(self.downloads(job),[])
 def test_lost_control_fence_cannot_publish_even_returned_terminal(self):
  job,claim,runner=self.setup_job();original=self.native._run_research_job
  def lost(j):
   original(j)
   with sqlite3.connect(self.control.path)as db:db.execute("UPDATE dispatch SET state='uncertain' WHERE id=?",(job,))
  with patch.object(self.native,'_run_research_job',side_effect=lost),self.assertRaises(Exception):runner.execute(claim,self.seal)
  self.assertEqual(self.downloads(job),[])
 def test_deadline_consumed_by_real_report_build_refuses_publication(self):
  from .builders import research_package as reports
  job,claim,runner=self.setup_job();original=reports.build_research_package
  def elapsed(req, **kwargs):
   raw=original(req, **kwargs);self.now[0]=claim['deadline'];return raw
  with patch.object(reports,'build_research_package',side_effect=elapsed),self.assertRaisesRegex(RunnerExecutionError,'runner_lease_lost'):runner.execute(claim,self.seal)
  self.assertEqual(self.downloads(job),[])
 def test_remote_cancel_at_final_heartbeat_wins_over_reserve(self):
  """Suppress report downloads when cancellation arrives at terminal confirmation."""
  from .search.session import bounded_timeout,SearchBudgetExceeded
  job,claim,runner=self.setup_job();original=self.native._run_research_job;client=runner.client;action=client.action
  def elapsed(j):
   """Move the fixture into the local report reserve."""
   self.now[0]=claim['deadline']-RESEARCH_FINALIZATION_SECONDS
   with self.assertRaises(SearchBudgetExceeded):bounded_timeout(1)
   original(j)
  def cancel(j,kind,*a,**kw):
   """Make the final ownership heartbeat return remote cancellation."""
   if kind=='renew':self.control.cancel(job)
   return action(j,kind,*a,**kw)
  with patch.object(self.native,'_run_research_job',side_effect=elapsed),patch.object(client,'action',side_effect=cancel):
   ack = runner.execute(claim,self.seal)
  self.assertEqual(ack['state'], 'cancelled')
  self.assertEqual(self.downloads(job),[])
