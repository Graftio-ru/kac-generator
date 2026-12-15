"""Persistent runner adapter for the EXISTING native research calculation.

Run on the runner's durable engine data volume at its stable container path.
No automatic resume: a local started/uncertain dispatch ID is never invoked
again, even after control transport or process restart. Native catalogue/cache
and manual-approval authority never migrate to the website control.
"""
import base64,hashlib,json,math,os,sqlite3,threading,time
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urlsplit
from urllib.error import URLError
from urllib.request import Request,urlopen
from .runner_protocol import canonical,digest,manifest,command,ProtocolError,MAX_JSON,MAX_ARTIFACT,MAX_TOTAL,CATALOGUE_ADMISSION_REPORT
from .runner_protocol import MODEL_STOP_REPORT, catalogue_admission_stop_valid, model_stop_report_reason
from .runner_protocol import SUPPLIER_HOLD_REASON, SUPPLIER_HOLD_REPORT, supplier_hold_report_valid
from .runner_protocol import CATALOGUE_PRICE_REFRESH, CATALOGUE_REFRESH_ACTOR, SELECTED_CARD_PHOTO
from .runner_protocol import ORDINARY_CARD_CHECKPOINTS, report_card_url
from .runner_saved_reports import saved_candidates as _saved_catalogue_candidates, saved_selected_photo_fields
class RunnerExecutionError(ValueError):pass

# Global research policy: 27 minutes acquisition + 3 minutes finalization
# inside the same 1800-second control claim. No lease/deadline extension.
RESEARCH_FINALIZATION_SECONDS=180
RESEARCH_MIN_WORK_SECONDS=30

_CONTROL_FAILURE_STAGES=frozenset({'heartbeat_rpc','snapshot_read','checkpoint_rpc','terminal_ownership','terminal_ack'})
_CONTROL_ERROR_TYPES=frozenset({'RunnerExecutionError','DispatchError','ProtocolError','StoreError','Invalid','Conflict','CatalogueStoreError','CatalogueConflict','ResearchControlError','ResearchProgressError','SearchBudgetExceeded','MethodControlError','MethodUnavailable','HTTPError','URLError','JSONDecodeError','UnicodeDecodeError','ValueError','TypeError','KeyError','OSError','TimeoutError','ConnectionError','ConnectionResetError','BrokenPipeError','SSLError','SSLCertVerificationError','ReadTimeout','ConnectTimeout','ConnectError','ReadError','WriteError','RemoteProtocolError','PoolTimeout','RuntimeError'})
_RUNNER_ERROR_CODES=frozenset({'runner_lease_lost','runner_native_unsettled','runner_finalization_budget_insufficient','runner_cancelled','runner_result_unacknowledged','runner_control_not_drained','runner_terminal_ownership_invalid',
                             'runner_card_checkpoint_too_large','runner_card_checkpoint_unacknowledged'})

_BUILD_DIAGNOSTIC_LIMIT = 64


def _build_refusal_diagnostic(error: Exception, requested_positions: list[dict]) -> dict | None:
    """Copy only proved native preflight facts for positions in the sealed build command."""
    from fastapi import HTTPException
    from .final_eligibility import (
        CATALOGUE_OFFER_REFUSAL_REASONS, CatalogueAcquisitionRequired, CatalogueOfferRefused,
        FinalEligibilityRefused,
    )

    if type(error) is not HTTPException or error.status_code != 422:
        return None
    cause = error.__cause__
    if type(cause) is CatalogueOfferRefused:
        if (type(cause.index) is not int or not 0 <= cause.index < len(requested_positions)
                or type(cause.position) is not int or abs(cause.position) >= 2**63
                or type(cause.slot) is not int or not 1 <= cause.slot <= 3
                or type(cause.reason) is not str or cause.reason not in CATALOGUE_OFFER_REFUSAL_REASONS):
            return None
        requested_number = requested_positions[cause.index].get('number')
        if type(requested_number) is not int or requested_number != cause.position:
            return None
        return dict(code='catalogue_offer_not_ready',
                    positions=[dict(position=cause.position, slot=cause.slot, reason=cause.reason)],
                    truncated=False)
    if type(cause) is FinalEligibilityRefused:
        diagnostic = FinalEligibilityRefused.diagnostic(cause)
        positions = diagnostic['positions']
        if any(row['required'] not in (1, 3) or row['eligible'] >= row['required']
               for row in positions):
            return None
        numbers = [row['position'] for row in positions]
    elif type(cause) is CatalogueAcquisitionRequired:
        detail = error.detail
        if (type(detail) is not dict or set(detail) != {'code', 'reason', 'positions'}
                or type(detail['code']) is not str or type(detail['reason']) is not str
                or detail['code'] != 'catalogue_acquisition_required'
                or type(detail['positions']) is not list):
            return None
        numbers = detail['positions']
        diagnostic = dict(code='catalogue_acquisition_required',
                          positions=numbers[:_BUILD_DIAGNOSTIC_LIMIT],
                          truncated=len(numbers) > _BUILD_DIAGNOSTIC_LIMIT)
    else:
        return None

    # Rows in one estimate can share a row number across source sheets.
    # Validate multiplicity without assuming that requested numbers are unique.
    if not numbers or any(type(number) is not int or abs(number) >= 2**63 for number in numbers):
        return None
    requested = Counter(row['number'] for row in requested_positions if type(row.get('number')) is int)
    if Counter(numbers) - requested:
        return None
    return diagnostic


def _build_refusal_message(diagnostic: dict) -> str:
    """Explain a closed diagnostic in the existing UI error field without using exception text."""
    positions = diagnostic['positions']
    more = ' и другие' if len(positions) > 3 or diagnostic['truncated'] else ''
    if diagnostic['code'] == 'catalogue_acquisition_required':
        numbers = ', '.join(map(str, positions[:3]))
        return f'Позиций нет в каталоге ({numbers}{more}). Сначала заполните каталог для этих позиций.'
    if diagnostic['code'] == 'catalogue_offer_not_ready':
        row, = positions
        reason = {
            'catalogue_offer_coverage_unverified': 'сводка источника не подтверждает сохранённое наблюдение',
            'catalogue_build_capture_unsettled': 'результат проверки карточки ещё не подтверждён',
            'catalogue_offer_current_contradiction': 'в журнале есть более новая противоречащая проверка карточки',
        }[row['reason']]
        return (f"Позиция №{row['position']}, предложение {row['slot']}: {reason}. "
                'Сверьте подтверждение источника перед сборкой.')
    counts = ', '.join(f"№{row['position']}: {row['eligible']} из {row['required']}" for row in positions[:3])
    return f'Недостаточно подтверждённых предложений ({counts}{more}). Проверьте цены и подтверждения поставщиков.'


def _catalogue_admission_report(snapshot, positions, job):
 """Require both no-write refusals, confirmed cleanup, and the original uncancelled input row."""
 stop=snapshot.get('catalogue_admission_stop')
 if (snapshot['status']!='error' or snapshot.get('error_code')!='catalogue_store_error'
     or snapshot.get('cancel_requested') or snapshot.get('first_stop')
     or snapshot.get('acquisition_mode')!='missing_data'
     or not catalogue_admission_stop_valid(stop,job)):
  return False
 index=stop['position_index']
 return index<len(positions) and positions[index].number==stop['position_number']


def _safe_error(error):
 """No exception messages, response bodies, headers, URLs or arbitrary names."""
 name=type(error).__name__
 status=getattr(error,'code',None)
 if type(status)is not int:status=getattr(error,'status_code',None)
 return {'error_type':name if name in _CONTROL_ERROR_TYPES else'Exception',
         'http_status':status if type(status)is int and 100<=status<=599 else None,
         'error_code':str(error)if isinstance(error,RunnerExecutionError)and str(error)in _RUNNER_ERROR_CODES else None}


def _point_photo_artifact(snapshot, cache):
 """Publish only the exact PNG under a manifest-safe alias, retaining original report bindings."""
 from copy import deepcopy

 row=snapshot['rows'][0]
 receipt=row[SELECTED_CARD_PHOTO]
 if receipt['reason_code']!='selected_card_observed':
  return snapshot, None
 offer,=row['offers']
 reference=offer['screenshot_context']
 filename=Path(reference).name
 path=cache/filename
 if reference!=filename or path.is_symlink() or path.resolve().parent!=cache.resolve():
  raise RunnerExecutionError('runner_selected_card_photo_invalid')
 if not path.is_file() or path.stat().st_size>MAX_ARTIFACT or path.suffix!='.png':
  raise RunnerExecutionError('runner_selected_card_photo_invalid')
 raw=path.read_bytes()
 if hashlib.sha256(raw).hexdigest()!=receipt['observation']['image_sha256']:
  raise RunnerExecutionError('runner_selected_card_photo_invalid')
 alias=f"selected-card-{receipt['operation_id']}.png"
 exported=deepcopy(snapshot)
 for field in ('offers','candidates'):
  quote,=exported['rows'][0][field]
  for key in ('screenshot_context','screenshot_product'):
   if quote.get(key)==reference:quote[key]=alias
 return exported,(alias,'image/png',raw)


class HTTPControl:
 """Explicit HTTPS machine client; no redirect, retry, secret output or proxy."""
 def __init__(self,origin,username,password):
  parts=urlsplit(origin)
  if parts.scheme!='https'or not parts.hostname or parts.path not in {'','/'}or parts.username or parts.password or parts.query or parts.fragment:raise RunnerExecutionError('runner_control_origin_invalid')
  self.origin=origin.rstrip('/');self.authorization='Basic '+base64.b64encode((username+':'+password).encode()).decode()
 def _request(self,path,value=None,*,raw=None,headers=None,method='POST'):
  from urllib.request import build_opener,HTTPRedirectHandler,ProxyHandler
  class NoRedirect(HTTPRedirectHandler):
   def redirect_request(self,*args,**kwargs):raise RunnerExecutionError('runner_redirect_denied')
  data=None if method=='GET'else raw if raw is not None else canonical(value)
  request=Request(self.origin+'/runner/v1/'+path,data=data,method=method,headers={'Authorization':self.authorization,'Content-Type':'application/json',**(headers or{})})
  with build_opener(ProxyHandler({}),NoRedirect()).open(request,timeout=10)as response:
   body=response.read(MAX_JSON+1)
   if len(body)>MAX_JSON:raise RunnerExecutionError('runner_response_too_large')
   return json.loads(body)
 def method_snapshot(self):return self._request('supplier-methods',method='GET')
 def claim(self,runner_id,seal):return self._request('claim',{'runner_id':runner_id,'source_seal':seal})
 def recovery_claim(self,seal):return self._request('approval-recovery',{'source_seal':seal})
 def action(self,job,action,token,fence,**fields):return self._request(f'jobs/{job}/{action}',dict(lease_token=token,fence=fence,**fields))
 def put_artifact(self,job,token,fence,entry,raw):return self._request(f'jobs/{job}/artifacts/{entry["sha256"]}',raw=raw,headers={'X-Runner-Lease':token,'X-Runner-Fence':str(fence),'X-Artifact':canonical(entry).decode()},method='PUT')
 def put_capture_source(self, job, token, fence, operation, reference, raw):
  """Hand off the bounded original bytes on their own machine-authenticated request."""
  return self._request(f'jobs/{job}/capture-sources/{operation}', raw=raw, method='PUT',
                       headers={'X-Runner-Lease':token,'X-Runner-Fence':str(fence),
                                'X-Capture-Reference':json.dumps(reference, ensure_ascii=True, separators=(',', ':')),
                                'X-Capture-SHA256':hashlib.sha256(raw).hexdigest()})
 def get_input(self,job,token,fence,entry):
  from urllib.request import build_opener,HTTPRedirectHandler,ProxyHandler
  class NoRedirect(HTTPRedirectHandler):
   def redirect_request(self,*args,**kwargs):raise RunnerExecutionError('runner_redirect_denied')
  request=Request(self.origin+f'/runner/v1/jobs/{job}/inputs/{entry["sha256"]}',headers={'Authorization':self.authorization,'X-Runner-Lease':token,'X-Runner-Fence':str(fence)},method='GET')
  with build_opener(ProxyHandler({}),NoRedirect()).open(request,timeout=10)as response:raw=response.read(MAX_ARTIFACT+1)
  if len(raw)!=entry['bytes']or hashlib.sha256(raw).hexdigest()!=entry['sha256']:raise RunnerExecutionError('runner_input_changed')
  return raw

class DirectControl:
 """In-process protocol transport for isolated integration; real store methods."""
 def __init__(self,control):self.control=control
 def claim(self,runner_id,seal):return self.control.claim(runner_id,seal)
 def recovery_claim(self,seal):return self.control.approval_recovery_claim(seal)
 def action(self,job,action,token,fence,**fields):
  """Dispatch in-process with the same separate renewal and progress modes as HTTP."""
  if action=='work-drained':return self.control.record_drained_work(job,token,fence)
  if action=='supplier-methods':return self.control.supplier_methods(job,token,fence,fields.get('report'))
  if action=='begin':return self.control.begin(job,token,fence)
  if action=='approval-authority':return self.control.approval_authority(job,token,fence)
  if action=='receipt-authority':return self.control.approval_recovery_authority(job,fields['recovery_token'])
  if action=='receipt-complete':return self.control.approval_recovery_complete(job,fields['recovery_token'],fields['public_snapshot'],fields['receipt_sha256'])
  if action=='receipt-missing':return self.control.approval_recovery_missing(job,fields['recovery_token'])
  if action=='heartbeat':return self.control.heartbeat(job,token,fence,fields['sequence'])
  if action=='renew':return self.control.renew(job,token,fence,fields['sequence'])
  if action=='checkpoint':return self.control.checkpoint(job,token,fence,fields['sequence'],fields['public_snapshot'],renew_lease=fields.get('renew_lease',True))
  if action=='complete':return self.control.complete(job,token,fence,fields['manifest'],fields['public_snapshot'],fields['outcome'])
  raise RunnerExecutionError('runner_action_unknown')
 def put_artifact(self,*args):return self.control.put_artifact(*args)
 def get_input(self,job,token,fence,entry):return self.control.input_file(job,entry["sha256"],token,fence)[0].read_bytes()

class NativeResearchRunner:
 def __init__(self,root,client,native,*,runner_id='runner',heartbeat_seconds=5,clock=time.time):
  self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True);self.path=self.root/'executions.sqlite3';self.client=client;self.native=native;self.runner_id=runner_id;self.heartbeat_seconds=heartbeat_seconds;self.clock=clock
  with sqlite3.connect(self.path)as db:db.execute('CREATE TABLE IF NOT EXISTS executions(job TEXT PRIMARY KEY,input_sha TEXT,state TEXT,native_job TEXT,ack TEXT)')
 def _state(self,job,state,ack=None):
  with sqlite3.connect(self.path)as db:db.execute('UPDATE executions SET state=?,ack=? WHERE job=?',(state,json.dumps(ack)if ack else None,job))
 def run_once(self):
  from .search.acquisition_source_intent import components
  seal=digest(components(Path(__file__).parent));claim=self.client.claim(self.runner_id,seal)
  if claim is None:return self.recover_receipt(seal)
  try:self.execute(claim,seal)
  finally:
   from .supplier_methods import bind_remote
   bind_remote(None)
  return claim['job_id']
 def recover_receipt(self,seal):
  from .server_auth import _runner_approval_command
  from .search import estimator_approval as approval
  grant=self.client.recovery_claim(seal)
  if grant is None:return None
  job=grant['job_id'];kind=grant['request']['kind'];payload=grant['request']['payload'];token=grant['recovery_token']
  def control():
   proof=self.client.action(job,'receipt-authority',None,None,recovery_token=token)
   if proof.get('source_seal')!=seal or proof.get('input_sha256')!=grant['input_sha256']or proof.get('actor')!=grant['actor']or proof.get('payload_sha256')!=digest(payload)or proof.get('kind')!=kind or proof.get('command_id')!=job:raise RunnerExecutionError('runner_receipt_claim_changed')
   return {k:proof[k]for k in ('command_id','kind','payload_sha256','actor')}
  try:
   with _runner_approval_command(job,kind,payload,grant['actor'],control=control):
    value=approval._read_committed_command(self.native._catalogue_store())
    if kind=='candidate_confirm':
     dto=self.native.CandidateApprovalConfirmRequest.model_validate(payload);result=self.native._project_approval_response(self.native._catalogue_store(),dto.position.to_result().position,dto.catalogue_ref,value)
    else:result={'approval':value}
   control();receipt_sha=digest(value);snap={'job_id':job,'command':kind,'status':'done','result':result,'receipt_sha256':receipt_sha}
   ack=self.client.action(job,'receipt-complete',None,None,recovery_token=token,public_snapshot=snap,receipt_sha256=receipt_sha)
   if ack.get('acknowledged')is not True:raise RunnerExecutionError('runner_receipt_unacknowledged')
   return job
  except approval.ApprovalInvalid:
   self.client.action(job,'receipt-missing',None,None,recovery_token=token);return None
 def execute(self, claim: dict, seal: str) -> dict:
  """Execute one sealed dispatch at most once and reconcile terminal authority.

  Persists begin_pending before the first state-changing RPC. Research and
  known-card work retain source identity, ownership, cancellation and deadline
  guards. A timer cutoff, drained supplier hold or confirmed catalogue stop may publish
  previously persisted raw rows after an acknowledged checkpoint. An unknown
  begin/completion outcome stays uncertain and is never automatically repeated.
  DONE for known cards excludes reports and full business readiness.
  Reports include navigation timings from the saved
  snapshot when present. Service price refresh uses a separate native operation
  with validated manual, scheduled, or one-card authority.
  The first heartbeat failure retains the current and previous timing cycles
  as bounded local evidence alongside its existing failure classification.
  """
  from .schemas import PositionIn,ResearchReportRequest
  from .search.session import research_session, SearchBudgetExceeded
  native=self.native;job=claim['job_id'];token=claim['lease_token'];fence=claim['fence'];request=claim['request']
  if claim['source_seal']!=seal or digest(request)!=claim['input_sha256']:raise RunnerExecutionError('runner_claim_changed')
  from .supplier_methods import bind_remote
  def method_control(action,payload):
   return self.client.action(job,'supplier-methods',token,fence,**({'report':payload}if action=='failure'else{}))
  bind_remote(method_control)
  envelope=command(request)
  if envelope['kind']==CATALOGUE_PRICE_REFRESH:
   if claim.get('actor')!=CATALOGUE_REFRESH_ACTOR:
    raise RunnerExecutionError('runner_service_command_refused')
   from .runner_price_refresh import execute_price_refresh
   payload = envelope['payload']
   return execute_price_refresh(self, claim, canary=payload.get('canary') is True, target=payload.get('target'),
                                network_diagnostic=payload.get('network_diagnostic') is True,
                                scheduled=payload.get('scheduled') is True)
  if envelope['kind']=='ordinary_card_reconciliation':
   return self._execute_ordinary_reconciliation(claim, envelope)
  if envelope['kind'].startswith('candidate_'):return self._execute_approval_command(claim,seal,envelope)
  if envelope['kind'] not in {'research', 'known_cards', 'known_cards_new_capture', SELECTED_CARD_PHOTO}:
   return self._execute_document_command(claim, seal, envelope)
  known_cards = envelope['kind'] in {'known_cards', 'known_cards_new_capture'}
  point_photo = envelope['kind'] == SELECTED_CARD_PHOTO
  bounded_card = known_cards or point_photo
  request=envelope['payload']
  positions=[PositionIn.model_validate(p)for p in request['positions']]
  # No upload/source rewriting. A required original upload must already exist
  # on this persistent native runner, else native source validation refuses.
  with sqlite3.connect(self.path)as db:
   try:db.execute("INSERT INTO executions VALUES(?,?,'begin_pending',?,NULL)",(job,claim['input_sha256'],job))
   except sqlite3.IntegrityError:raise RunnerExecutionError('runner_execution_already_attempted')from None
  lost=threading.Event();stop=threading.Event();worker=None;publisher=None
  renewal_sequence=0;checkpoint_sequence=0
  reserve_stop=threading.Event();external_cancel=threading.Event();finalization_phase='native_start'
  native_snapshot_persisted = False
  execution_uncertain = False
  archive_transfer = None
  known_card_diagnostic = None
  checkpoint_lock = threading.Lock()
  pending_cards = {}
  card_checkpoint_failed = threading.Event()
  progress_stop = threading.Event()
  frozen_partial_snapshot = None
  point_store = point_view = None
  point_wake = threading.Event()
  point_locked = threading.Event()
  point_lock_ack = threading.Event()
  point_checkpoint_saved = False
  point_lease_cutoff = None
  work_deadline=claim['deadline']-RESEARCH_FINALIZATION_SECONDS
  first_control_failure=[None];failure_lock=threading.Lock()
  def control_failure(stage,error,*,heartbeat_timing=None):
   """Persist the first safe failure and its optional bounded timing evidence."""
   if stage not in _CONTROL_FAILURE_STAGES:raise RunnerExecutionError('runner_terminal_ownership_invalid')
   with failure_lock:
    if first_control_failure[0]is None:
     first_control_failure[0]=dict(stage=stage,observed_at=self.clock(),**_safe_error(error))
     if heartbeat_timing is not None:
      first_control_failure[0]['heartbeat_timing']=heartbeat_timing
    value=dict(first_control_failure[0])
   # Retain the first channel cause before any later generic terminal failure.
   # A failed diagnostic write never replaces the authoritative original cause.
   try:
    with sqlite3.connect(self.path)as db:db.execute("UPDATE executions SET ack=? WHERE job=? AND state='started'",(json.dumps({'first_control_failure':value}),job))
   except Exception:pass
  def ownership_lost():
   """Latch an expired native CONTROL fence before work can enter or commit."""
   # Acquisition cancellation is not dispatch ownership loss. This latch is
   # sticky and is NEVER cleared by a terminal-only ownership confirmation.
   if (lost.is_set() or self.clock()>=claim['deadline']
       or (point_photo and point_lease_cutoff is not None and time.monotonic()>=point_lease_cutoff)):
    lost.set()
    if job in native.RESEARCH_JOBS:native.RESEARCH_JOBS[job]['cancel_requested']=True
    return True
   return False
  def stop_background():
   """Drain progress first, keeping renewals active until progress has stopped."""
   progress_stop.set()
   if publisher:publisher.join(timeout=12)
   if publisher and publisher.is_alive():raise RunnerExecutionError('runner_control_not_drained')
   stop.set()
   point_wake.set()
   if worker:worker.join(timeout=12)
   if worker and worker.is_alive():raise RunnerExecutionError('runner_control_not_drained')
  def renew():
   """Use independent renewal for research and the existing heartbeat for card commands."""
   nonlocal renewal_sequence,checkpoint_sequence,point_lease_cutoff
   if bounded_card:
    checkpoint_sequence+=1
    sent=time.monotonic()
    proof=self.client.action(job,'heartbeat',token,fence,sequence=checkpoint_sequence)
    if point_photo:
     validate_terminal_proof(proof)
     until,remaining=proof['lease_until'],proof['lease_remaining']
     if (type(until) not in (int,float) or not math.isfinite(until)
         or type(remaining) not in (int,float) or not math.isfinite(remaining)
         or until>claim['deadline'] or self.clock()>=until or time.monotonic()>=sent+remaining):
      raise RunnerExecutionError('runner_lease_lost')
     point_lease_cutoff=sent+remaining
    return proof
   renewal_sequence+=1
   return self.client.action(job,'renew',token,fence,sequence=renewal_sequence)
  def with_card_checkpoints(snapshot):
   """Project the original pending set without allowing older native progress to replace it."""
   if pending_cards:
    return dict(snapshot, **{ORDINARY_CARD_CHECKPOINTS:list(pending_cards.values())})
   if ORDINARY_CARD_CHECKPOINTS in snapshot:
    snapshot=dict(snapshot)
    snapshot.pop(ORDINARY_CARD_CHECKPOINTS)
   return snapshot

  def publish(snapshot, *, card_admission=False):
   """Publish an ordered checkpoint, enforcing the existing RPC limit at card admission."""
   nonlocal checkpoint_sequence
   snapshot=with_card_checkpoints(snapshot)
   checkpoint_sequence+=1
   fields=dict(sequence=checkpoint_sequence,public_snapshot=snapshot,renew_lease=bounded_card)
   if card_admission and len(canonical(dict(lease_token=token,fence=fence,**fields)))>MAX_JSON:
    raise RunnerExecutionError('runner_card_checkpoint_too_large')
   return self.client.action(job,'checkpoint',token,fence,**fields)
  def validate_terminal_proof(proof):
   """Validate the established fence reply and the point command's granted lease fields."""
   keys={'owned','cancel_requested','deadline'}
   if point_photo:keys.update({'lease_until','lease_remaining'})
   if (type(proof)is not dict or set(proof)!=keys or proof['owned']is not True
       or type(proof['cancel_requested'])is not bool or type(proof['deadline'])not in(int,float)
       or not math.isfinite(proof['deadline'])or proof['deadline']!=claim['deadline']or self.clock()>=claim['deadline']):raise RunnerExecutionError('runner_terminal_ownership_invalid')
  def terminal_owned(snapshot,proof=None):
   """Publish a drained error under live ownership and keep timings local."""
   nonlocal finalization_phase
   finalization_phase='terminal_ownership'
   # Only already-drained, durably read failed/cancelled native work qualifies.
   # No replay, lease revival, successful DONE salvage or report fabrication.
   if type(snapshot)is not dict or snapshot.get('job_id')!=job or snapshot.get('status')not in {'error','cancelled'}:raise RunnerExecutionError('runner_native_unsettled')
   stop_background()
   if self.clock()>=claim['deadline']:raise RunnerExecutionError('runner_lease_lost')
   if proof is None:
    try:proof=renew()
    except Exception as error:control_failure('terminal_ownership',error);raise
   validate_terminal_proof(proof)
   failed=with_card_checkpoints(dict(snapshot,business_complete=False,report_unavailable=True,
    runner_terminal_ownership_confirmed=True,runner_acquisition_interrupted=lost.is_set()))
   if first_control_failure[0]is not None:
    public_failure = dict(first_control_failure[0])
    public_failure.pop('heartbeat_timing', None)
    failed['first_control_failure'] = public_failure
   finalization_phase='terminal_ack'
   try:ack=self.client.action(job,'complete',token,fence,manifest=[],public_snapshot=failed,outcome=failed['status'])
   except Exception as error:control_failure('terminal_ack',error);raise
   if type(ack)is not dict or ack.get('acknowledged')is not True or ack.get('state')!=failed['status']:raise RunnerExecutionError('runner_result_unacknowledged')
   retained=dict(ack,terminal_without_reports=True)
   if first_control_failure[0]is not None:retained['first_control_failure']=dict(first_control_failure[0])
   self._state(job,'acknowledged',retained)
   return ack
  def check():
   if ownership_lost():return True
   return external_cancel.is_set()or(bool(native.RESEARCH_JOBS.get(job,{}).get('cancel_requested'))and not reserve_stop.is_set())
  def native_check():
   if check():return True
   if self.clock()>=work_deadline:
    reserve_stop.set();native.RESEARCH_JOBS[job]['cancel_requested']=True
    return True
   return False
  def stop_on_control_loss():
   """Latch an unsafe control state before permitting native work to continue."""
   lost.set()
   if job in native.RESEARCH_JOBS:native.RESEARCH_JOBS[job]['cancel_requested']=True

  def checkpoint_once(stage):
   """Read and publish one snapshot while the caller owns the publication lock."""
   if progress_stop.is_set() or ownership_lost():return
   stage[0]='snapshot_read'
   snapshot=frozen_partial_snapshot if frozen_partial_snapshot is not None else native._research_store().public(job)
   if progress_stop.is_set() or ownership_lost():return
   stage[0]='checkpoint_rpc'
   saved=publish(snapshot)
   if type(saved)is not dict or saved.get('persisted')is not True:
    raise RunnerExecutionError('runner_result_unacknowledged')

  def card_checkpoint(operation, index, generation, *, pending):
   """Fence the registered card before I/O, and retire only native-settled operations."""
   operation_id=operation['operation_id']
   with checkpoint_lock:
    if not pending:
     pending_cards.pop(operation_id,None)
     return
    if native_check():
     raise SearchBudgetExceeded('Задание остановлено до проверки карточки')
    stage='snapshot_read'
    try:
     if operation_id in pending_cards:
      raise RunnerExecutionError('runner_card_checkpoint_replayed')
     url=operation['url']
     host=operation['host']
     pending_cards[operation_id]=dict(
      version=1,job_id=job,fence=fence,position_index=index,position_number=positions[index].number,
      generation=generation,product_id=operation['product_id'],operation_id=operation_id,host=host,
      url=report_card_url(url,host),url_sha256=hashlib.sha256(url.encode()).hexdigest())
     snapshot=native._research_store().public(job)
     if native_check():
      raise SearchBudgetExceeded('Задание остановлено до проверки карточки')
     stage='checkpoint_rpc'
     saved=publish(snapshot,card_admission=True)
     if type(saved)is not dict or saved.get('persisted')is not True or type(saved.get('cancel_requested'))is not bool:
      raise RunnerExecutionError('runner_card_checkpoint_unacknowledged')
     if saved['cancel_requested']:
      external_cancel.set()
      native.RESEARCH_JOBS[job]['cancel_requested']=True
    except SearchBudgetExceeded:
     raise
    except Exception as error:
     card_checkpoint_failed.set()
     stop_on_control_loss()
     control_failure(stage,error)
     raise
    if native_check():
     raise SearchBudgetExceeded('Задание остановлено до проверки карточки')

  def point_ack(callback, stage):
   """Require one fresh acknowledged CONTROL fence without retrying an ambiguous response."""
   from .selected_card_photo import PointCheckpointFailed

   try:
    with checkpoint_lock:
     if ownership_lost():raise RunnerExecutionError('runner_lease_lost')
     return callback()
   except Exception as error:
    stop_on_control_loss()
    control_failure(stage,error)
    raise PointCheckpointFailed() from error

  def point_confirm():
   """Reconfirm remote ownership immediately before native supplier transport."""
   from .selected_card_photo import PointCancelled, PointRefused

   def confirm():
    """Validate the same fence while holding the heartbeat sequence lock."""
    reply=renew()
    validate_terminal_proof(reply)
    if reply['cancel_requested']:external_cancel.set()
   point_ack(confirm,'heartbeat_rpc')
   if external_cancel.is_set():raise PointCancelled('selected_card_cancelled')
   if native_check():raise PointRefused('selected_card_cancelled')

  def point_confirm_locked():
   """Wait briefly for an after-lock heartbeat on CONTROL's separate database."""
   from .selected_card_photo import PointCheckpointFailed, PointRefused

   if native_check():raise PointRefused('selected_card_cancelled')
   point_lock_ack.clear()
   point_locked.set()
   point_wake.set()
   if (not point_lock_ack.wait(2.0) or ownership_lost() or point_lease_cutoff is None
       or time.monotonic()>=point_lease_cutoff):
    stop_on_control_loss()
    raise PointCheckpointFailed()
   if native_check():raise PointRefused('selected_card_cancelled')

  def point_publish(receipt, *, offer=None, terminal=False):
   """Publish a singleton native row and require its durable CONTROL checkpoint ACK."""
   from .selected_card_photo_receipt import receipt_text

   nonlocal point_checkpoint_saved
   offers=[offer] if offer is not None else []
   row=dict(status='partial',reason=receipt_text(receipt),
            offers=offers,candidates=offers,source_checks=[],diagnostics=[],
            found=len(offers),proof_ready_sources=len(offers),required_sources=3,
            **{SELECTED_CARD_PHOTO:receipt})
   cancelled=receipt['reason_code']=='selected_card_cancelled' or external_cancel.is_set()
   native.RESEARCH_JOBS[job].update(command=SELECTED_CARD_PHOTO,partial=True,business_complete=False,completed=int(terminal),
       status=('cancelled' if cancelled else 'done') if terminal else 'running')
   native._publish_catalogue_row(job,0,row,terminal=terminal)
   native._save_research_job(job,force=True)
   point_checkpoint_saved=True

   def acknowledge():
    """Save only this exact native receipt under the current CONTROL sequence."""
    saved=publish(native._research_store().public(job))
    if (type(saved)is not dict or saved.get('persisted') is not True
        or type(saved.get('cancel_requested')) is not bool):
     raise RunnerExecutionError('runner_result_unacknowledged')
    if saved['cancel_requested']:external_cancel.set()
   point_ack(acknowledge,'checkpoint_rpc')

  def heartbeat():
   """Renew research on monotonic time; preserve the legacy card-command cadence."""
   origin=time.monotonic()
   origin_wall=self.clock()
   due=origin+self.heartbeat_seconds
   previous=None
   while not stop.is_set():
    if point_photo:
     point_wake.wait(max(0,due-time.monotonic()))
     point_wake.clear()
     locked_check=point_locked.is_set()
     if locked_check:point_locked.clear()
     if stop.is_set():return
    elif stop.wait(max(0,due-time.monotonic())):
     return
    else:
     locked_check=False
    woke=time.monotonic()
    cycle=dict(due_ms=int((due-origin)*1000),woke_ms=int((woke-origin)*1000))
    stage=['heartbeat_rpc']
    try:
     with checkpoint_lock if bounded_card else nullcontext():
      started=time.monotonic()
      cycle.update(heartbeat_sequence=(checkpoint_sequence if bounded_card else renewal_sequence)+1,
                   heartbeat_started_ms=int((started-origin)*1000))
      control=renew()
      cycle['heartbeat_returned_ms']=int((time.monotonic()-origin)*1000)
      validate_terminal_proof(control)
      if control['cancel_requested']:
       external_cancel.set()
       native.RESEARCH_JOBS[job]['cancel_requested']=True
      elif self.clock()>=work_deadline:
       reserve_stop.set()
       native.RESEARCH_JOBS[job]['cancel_requested']=True
      if known_cards:checkpoint_once(stage)
    except Exception as error:
     stop_on_control_loss()
     cycle['failed_ms']=int((time.monotonic()-origin)*1000)
     control_failure(stage[0],error,heartbeat_timing=dict(
      fence=fence,origin_wall=origin_wall,previous=previous,failed=cycle))
     return
    finally:
     if locked_check:point_lock_ack.set()
    previous=cycle
    returned=time.monotonic()
    due=returned+self.heartbeat_seconds if bounded_card else max(due+self.heartbeat_seconds,returned)

  def checkpoints():
   """Keep a timed-out intermediate save from causing lease loss or being replayed."""
   while not progress_stop.wait(self.heartbeat_seconds):
    stage=['snapshot_read']
    try:
     with checkpoint_lock:checkpoint_once(stage)
    except Exception as error:
     # A timeout may hide the outcome of one checkpoint. Keep renewing but
     # stop background saves; any terminal checkpoint uses its own sequence.
     timeout = isinstance(error,TimeoutError) or (
      isinstance(error,URLError) and isinstance(error.reason,TimeoutError))
     if stage[0]!='checkpoint_rpc' or not timeout:stop_on_control_loss()
     control_failure(stage[0],error)
     return
  try:
   # Refuse inadequate native time; no new work is admitted into the reserve.
   if work_deadline-self.clock()<RESEARCH_MIN_WORK_SECONDS:raise RunnerExecutionError('runner_finalization_budget_insufficient')
   # Irreversible local marker precedes even begin; unknown ACK never runs.
   self.client.action(job,'begin',token,fence);self._state(job,'started')
   acquisition_mode = 'missing_data' if bounded_card else request['acquisition_mode']
   native._start_research_job(positions, acquisition_mode=acquisition_mode, _runner_job_id=job)
   worker=threading.Thread(target=heartbeat,daemon=True)
   worker.start()
   if not bounded_card:
    publisher=threading.Thread(target=checkpoints,daemon=True)
    publisher.start()
   deadline=time.monotonic()+max(0,work_deadline-self.clock())
   with research_session(deadline=deadline,cancelled=native_check):
    if not point_photo and native_check():raise RunnerExecutionError('runner_lease_lost')
    finalization_phase='native_acquisition'
    if point_photo:
     from .selected_card_photo import PointDependencies, SelectedCardPhotoRun
     from .search.catalogue_images import CatalogueImageStore
     point_store=native._catalogue_store()

     def point_images():
      """Keep the point image local until its exact CONTROL artifact is registered."""
      return CatalogueImageStore(native.CACHE_DIR)
     dependencies=PointDependencies(point_store,native._browser_factory,point_images,
                                     point_publish,point_confirm,point_confirm_locked,native._offer_to_dict)
     if 'authorization' in request:
      from .search.known_capture_intent import owned_capture_command
      with owned_capture_command(claim,seal,native.CACHE_DIR,native_check,point_spend_fence=point_confirm_locked) as intent:
       point_view=SelectedCardPhotoRun(job,positions[0],request,dependencies,intent=intent).run()
     else:
      point_view=SelectedCardPhotoRun(job,positions[0],request,dependencies).run()
    elif known_cards:
     if envelope['kind'] == 'known_cards_new_capture':
      from .search.known_capture_intent import owned_capture_command, KnownCaptureRefused
      try:
       with owned_capture_command(claim, seal, native.CACHE_DIR, native_check):
        native._run_known_cards_job(job, request['targets'], extract=request['extract'])
      except KnownCaptureRefused:
       # A known authority refusal is a truthful native error, never a pending success.
       native.RESEARCH_JOBS[job].update(status='error', error_code='known_capture_authority_refused',
           error='Разрешение нового захвата недействительно; повтор автоматически не выполняется')
       native._save_research_job(job)
     else:
      known_card_diagnostic = native._run_known_cards_job(
       job, request['targets'], extract=request['extract'],
       network_diagnostic=request.get('network_diagnostic') is True,
      )
    else:
     from .config import settings
     from .runner_capture_transfer import RunnerCaptureTransfer
     from .search.acquisition_source_archive import archive_control_session
     from .search.committed_acquisition import ordinary_card_checkpoint_scope
     if settings.s3_capture_source_archive_enabled and settings.s3_capture_source_archive_via_control:
      archive_transfer = RunnerCaptureTransfer(self.client, job, token, fence)
     with archive_control_session(archive_transfer), ordinary_card_checkpoint_scope(
         card_checkpoint if acquisition_mode == 'missing_data' else None):
      native._run_research_job(job)  # Actual current native calculation entry.
   finalization_phase='freeze_snapshot'
   try:snapshot=native._research_store().public(job)
   except Exception as error:control_failure('snapshot_read',error);raise
   if type(snapshot)is not dict or snapshot.get('job_id')!=job or snapshot.get('status')not in {'done','error','cancelled'}:raise RunnerExecutionError('runner_native_unsettled')
   native_snapshot_persisted = True
   if card_checkpoint_failed.is_set():
    raise RunnerExecutionError('runner_card_checkpoint_unacknowledged')
   if known_cards and snapshot['status'] == 'done':
    # Joining the heartbeat precedes one fresh same-fence terminal proof. Local
    # cancellation is checked on both sides of that RPC; unknown ACK is not retried.
    finalization_phase = 'terminal_ownership'
    stop_background()
    if ownership_lost():
     raise RunnerExecutionError('runner_lease_lost')
    if check():
     raise RunnerExecutionError('runner_cancelled')
    try:
     proof = renew()
    except Exception as error:
     control_failure('terminal_ownership', error)
     raise
    validate_terminal_proof(proof)
    if proof['cancel_requested'] or check():
     raise RunnerExecutionError('runner_cancelled')
    snapshot = dict(
     snapshot, business_complete=False, report_unavailable=True,
     known_cards_scope_complete=True,
    )
    # The observer result is separate from native progress and only this live
    # fence may publish it after Chromium and the heartbeat have closed.
    if known_card_diagnostic is not None:
     snapshot['network_diagnostic'] = known_card_diagnostic
    finalization_phase = 'terminal_ack'
    try:
     ack = self.client.action(
      job, 'complete', token, fence,
      manifest=[], public_snapshot=snapshot, outcome='done',
     )
    except Exception as error:
     control_failure('terminal_ack', error)
     raise
    if (
     type(ack) is not dict
     or ack.get('acknowledged') is not True
     or ack.get('state') != 'done'
    ):
     raise RunnerExecutionError('runner_result_unacknowledged')
    self._state(job, 'acknowledged', dict(ack, terminal_without_reports=True))
    return ack
   native_terminal = snapshot
   catalogue_report = not known_cards and _catalogue_admission_report(snapshot,positions,job)
   model_stop_reason = None if known_cards else model_stop_report_reason(snapshot)
   model_report = model_stop_reason is not None
   time_reserved = reserve_stop.is_set()
   deadline_report = time_reserved and not known_cards
   supplier_report = not known_cards and not deadline_report and supplier_hold_report_valid(snapshot,job)
   # Interrupted research uses the acknowledged snapshot without reopening
   # the catalogue, requalifying prices or attaching cached images.
   saved_report = catalogue_report or deadline_report or model_report or supplier_report
   interruption_reason = model_stop_reason
   if catalogue_report:
    interruption_reason = 'Каталог изменился перед сбором; показаны сохранённые результаты'
   elif deadline_report and interruption_reason is None:
    interruption_reason = 'Лимит времени сбора исчерпан'
   elif supplier_report:
    interruption_reason = SUPPLIER_HOLD_REASON
   partial_report_allowed = saved_report or time_reserved
   if not point_photo and snapshot['status'] in {'error','cancelled'} and (
       not partial_report_allowed or lost.is_set() or external_cancel.is_set()
   ):
    finalization_phase='terminal_ack'
    return terminal_owned(snapshot)
   if ownership_lost():raise RunnerExecutionError('runner_lease_lost')
   if not point_photo and snapshot['status']=='done'and check():raise RunnerExecutionError('runner_cancelled')
   outcome=snapshot['status']
   if model_report:
    snapshot = dict(snapshot, partial=True, finalization_reason=MODEL_STOP_REPORT, business_complete=False)
   elif catalogue_report:
    snapshot=dict(snapshot,partial=True,finalization_reason=CATALOGUE_ADMISSION_REPORT,business_complete=False)
   elif time_reserved and not point_photo:
    snapshot=dict(snapshot,partial=True,finalization_reason='research_time_reserved',business_complete=False)
   elif supplier_report:
    snapshot=dict(snapshot,partial=True,finalization_reason=SUPPLIER_HOLD_REPORT,business_complete=False)
   if saved_report:
    # Persist the final prices and interruption reason before optional export work.
    # Later checkpoints keep publishing this same snapshot within the lease.
    with checkpoint_lock:
     if ownership_lost():
      raise RunnerExecutionError('runner_lease_lost')
     snapshot = with_card_checkpoints(snapshot)
     try:
      saved = publish(snapshot)
     except Exception as error:
      control_failure('checkpoint_rpc', error)
      raise
     if (type(saved) is not dict or saved.get('persisted') is not True
         or type(saved.get('cancel_requested')) is not bool):
      raise RunnerExecutionError('runner_result_unacknowledged')
     frozen_partial_snapshot = snapshot
    if saved['cancel_requested']:
     external_cancel.set()
     return terminal_owned(native_terminal if catalogue_report or supplier_report else snapshot)
   # Report projection is still the native runner authority, never client prices.
   rows=[]
   navigation_timings=[]
   for index,position in enumerate(positions):
    row=(snapshot.get('rows')or[])[index]if index<len(snapshot.get('rows')or[])else None
    data=position.model_dump(mode='json')
    if saved_report:
     data.update(offers=[],candidates=[])
    if row:
     if saved_report and (row.get('index')!=index or row.get('number')!=position.number):
      raise RunnerExecutionError('runner_native_unsettled')
     data.update(offers=[] if saved_report else row.get('offers',[]),
                 candidates=_saved_catalogue_candidates(row) if saved_report else row.get('candidates',[]),
                 source_checks=row.get('source_checks',[]),research_status=row.get('status',''),research_reason=row.get('reason',''))
     if saved_report:
      data.update(saved_selected_photo_fields(row,job))
     if point_photo:
      data.update(research_target=3,catalogue_read=True)
     navigation=row.get('metrics',{}).get('stages',{}).get('navigation')
     if navigation:
      navigation_timings.append((position.number,navigation['calls'],navigation['seconds'],navigation['errors']))
    rows.append(data)
   from .search.catalogue_projection import catalogue_scope,saved_catalogue_report_scope
   from .builders.research_report_xlsx import build_research_report
   from .builders.research_package import build_research_package,can_reuse_standalone_workbook
   if catalogue_report and not any(row['candidates'] for row in rows):
    return terminal_owned(native_terminal)
   try:
    finalization_phase = 'current_projection'
    report_request = ResearchReportRequest.model_validate({'positions': rows})
    if point_photo:
     report_scope = catalogue_scope(point_store,snapshot=point_view) if point_view is not None else saved_catalogue_report_scope()
    elif saved_report:
     report_scope = saved_catalogue_report_scope()
    else:
     export_options = {'local_only': True} if interruption_reason is not None else {}
     report_request, store, view, _ = native._catalogue_export_snapshot(report_request, **export_options)
     report_scope = catalogue_scope(store,snapshot=view)
    finalization_phase = 'report_build'
    report_options = {'interruption_reason': interruption_reason} if interruption_reason is not None else {}
    if navigation_timings:
     report_options['navigation_timings'] = navigation_timings
    with report_scope:
     workbook = build_research_report(report_request, **report_options)
     reusable = workbook if can_reuse_standalone_workbook(report_request) else None
     package = build_research_package(report_request, standalone_workbook=reusable, **report_options)
    artifacts=[('supplier-research-summary.xlsx','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',workbook),('supplier-research-package.zip','application/zip',package)]
    # Register only exact local native image basenames; arbitrary source paths
    # and unsupported external references never become control download routes.
    seen=set()
    def images(value):
     """Register runner-owned local screenshot bytes used by the normal export."""
     if isinstance(value,dict):
      for key,child in value.items():
       if key in {'screenshot_product','screenshot_context','screenshot_requisites'}and isinstance(child,str)and child:
        path=Path(child);path=path if path.is_absolute()else native.CACHE_DIR/path
        root=native.CACHE_DIR.resolve()
        if not path.is_symlink()and path.resolve().parent==root and path.is_file()and path.suffix.lower()in {'.png','.jpg','.jpeg'}and path.name not in seen:
         seen.add(path.name)
         if path.stat().st_size<=MAX_ARTIFACT:artifacts.append((path.name,'image/png'if path.suffix.lower()=='.png'else'image/jpeg',path.read_bytes()))
       else:images(child)
     elif isinstance(value,list):
      for child in value:images(child)
    # Saved-report delivery has only two files regardless of cached evidence count.
    if point_photo:
     snapshot,attachment=_point_photo_artifact(snapshot,native.CACHE_DIR)
     if attachment is not None:artifacts.append(attachment)
    elif not saved_report:
     images(snapshot)
    entries=[{'name':name,'content_type':kind,'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}for name,kind,raw in artifacts];manifest(entries)
   except Exception as error:
    if interruption_reason is None or ownership_lost():
     raise
    # A local export failure must not prevent delivery of the saved terminal rows.
    failure = dict(phase=finalization_phase, **_safe_error(error))
    return terminal_owned(dict(snapshot, partial_report_failure=failure))
   finalization_phase='publish_artifacts'
   for entry,(_,_,raw)in zip(entries,artifacts):
    if ownership_lost():raise RunnerExecutionError('runner_lease_lost')
    self.client.put_artifact(job,token,fence,entry,raw)
   finalization_phase='terminal_ownership'
   stop_background()
   if ownership_lost():raise RunnerExecutionError('runner_lease_lost')
   try:control=renew()
   except Exception as error:control_failure('terminal_ownership',error);raise
   validate_terminal_proof(control)
   if control['cancel_requested'] and not point_photo:
    if snapshot['status']in {'error','cancelled'}:
     finalization_phase='terminal_ack'
     return terminal_owned(native_terminal if catalogue_report or supplier_report else snapshot,proof=control)
    raise RunnerExecutionError('runner_cancelled')
   if ownership_lost():raise RunnerExecutionError('runner_lease_lost')
   finalization_phase='terminal_ack'
   try:ack=self.client.action(job,'complete',token,fence,manifest=entries,public_snapshot=snapshot,outcome=outcome)
   except Exception as error:control_failure('terminal_ack',error);raise
   if ack.get('acknowledged')is not True:raise RunnerExecutionError('runner_result_unacknowledged')
   self._state(job,'acknowledged',ack)
   return ack
  except BaseException as error:
   # First typed boundary survives generic control uncertainty. Never include
   # exception messages, source bodies, credentials or provider response text.
   diagnostic={'first_finalization_error':dict(phase=finalization_phase,observed_at=self.clock(),
       work_deadline=work_deadline,control_deadline=claim['deadline'],reserve_stop=reserve_stop.is_set(),
       external_cancel=external_cancel.is_set(),lost_at_failure=lost.is_set(),**_safe_error(error))}
   if first_control_failure[0]is not None:diagnostic['first_control_failure']=dict(first_control_failure[0])
   self._state(job,'uncertain',diagnostic);lost.set()
   execution_uncertain = True
   if job in native.RESEARCH_JOBS:native.RESEARCH_JOBS[job]['cancel_requested']=True
   raise
  finally:
   if archive_transfer is not None:
    archive_transfer.close()
   progress_stop.set()
   stop.set()
   point_wake.set()
   if publisher:publisher.join(timeout=12)
   if worker:worker.join(timeout=12)
   if (execution_uncertain and ((point_photo and point_checkpoint_saved)
       or (not known_cards and native_snapshot_persisted and publisher is not None and not publisher.is_alive()))
       and worker is not None and not worker.is_alive()):
    # This call runs only after native/report code unwound and the heartbeat
    # exited. A transport failure leaves power in its existing guarded state.
    try:
     self.client.action(job, 'work-drained', token, fence)
    except Exception:
     pass

 def _execute_ordinary_reconciliation(self, claim, envelope):
  """Read one exact native reservation under the normal one-shot fenced queue.

  No native app entry, supplier adapter, CatalogueStore or catalogue writer is
  invoked. Unknown begin/complete acknowledgements stay uncertain, never replay.
  """
  from .ordinary_card_reconciliation import read_catalogue, KIND
  from .config import BASE_DIR
  job=claim['job_id'];token=claim['lease_token'];fence=claim['fence']
  with sqlite3.connect(self.path) as db:
   try:db.execute("INSERT INTO executions VALUES(?,?,'begin_pending',?,NULL)",(job,claim['input_sha256'],job))
   except sqlite3.IntegrityError:raise RunnerExecutionError('runner_execution_already_attempted') from None
  try:
   self.client.action(job,'begin',token,fence)
   self._state(job,'started')
   try:
    result=read_catalogue(Path(BASE_DIR)/'catalogue.sqlite3',envelope['payload'])
   except (OSError,sqlite3.Error,ValueError,KeyError,TypeError):
    selection=envelope['payload']
    result=dict(origin_job_id=selection['job_id'],operation_id=selection['operation_id'],outcome='evidence_unavailable',observation_id=None)
   if self.clock()>=claim['deadline']:raise RunnerExecutionError('runner_deadline_exceeded')
   renewed=self.client.action(job,'heartbeat',token,fence,sequence=1)
   if type(renewed.get('cancel_requested')) is not bool:raise RunnerExecutionError('runner_result_unacknowledged')
   outcome='cancelled' if renewed['cancel_requested'] else 'done'
   snapshot=(dict(job_id=job,command=KIND,status=outcome,error_code='ordinary_card_cancelled')
             if outcome=='cancelled' else dict(job_id=job,command=KIND,status='done',result=result))
   ack=self.client.action(job,'complete',token,fence,manifest=[],public_snapshot=snapshot,outcome=outcome)
   if ack.get('acknowledged') is not True:raise RunnerExecutionError('runner_result_unacknowledged')
   self._state(job,'acknowledged',ack)
   return ack
  except BaseException:
   self._state(job,'uncertain')
   raise

 def _approval_artifacts(self,job,token,fence,result):
  entries=[];offer=result.get('offer',{})if isinstance(result,dict)else{}
  from .config import CACHE_DIR
  root=Path(CACHE_DIR).resolve()
  for key in ('screenshot_product','screenshot_context','screenshot_requisites'):
   name=offer.get(key)
   if not name:continue
   if type(name)is not str or Path(name).name!=name:raise RunnerExecutionError('runner_approval_image_path_invalid')
   path=root/name
   if path.is_symlink()or not path.is_file()or path.resolve().parent!=root:raise RunnerExecutionError('runner_approval_image_missing')
   if path.stat().st_size>MAX_ARTIFACT:raise RunnerExecutionError('runner_approval_image_too_large')
   raw=path.read_bytes();entry={'name':name,'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest(),'content_type':'application/json'if path.suffix=='.json'else'image/jpeg'if path.suffix.lower()in {'.jpg','.jpeg'}else'image/png'}
   if entry not in entries:self.client.put_artifact(job,token,fence,entry,raw);entries.append(entry)
  return entries
 def _execute_approval_command(self,claim,seal,envelope):
  from .server_auth import _runner_approval_command
  from .search import estimator_approval as approval
  from fastapi import HTTPException
  native=self.native;job=claim['job_id'];token=claim['lease_token'];fence=claim['fence'];kind=envelope['kind'];payload=envelope['payload']
  with sqlite3.connect(self.path)as db:
   try:db.execute("INSERT INTO executions VALUES(?,?,'begin_pending',?,NULL)",(job,claim['input_sha256'],job))
   except sqlite3.IntegrityError:raise RunnerExecutionError('runner_execution_already_attempted')from None
  sequence=[0]
  def control():
   if self.clock()>=claim['deadline']:raise RunnerExecutionError('runner_deadline_exceeded')
   proof=self.client.action(job,'approval-authority',token,fence)
   if proof.get('source_seal')!=seal or proof.get('input_sha256')!=claim['input_sha256']or proof.get('actor')!=claim.get('actor')or proof.get('payload_sha256')!=digest(payload)or proof.get('kind')!=kind or proof.get('command_id')!=job:raise RunnerExecutionError('runner_approval_claim_changed')
   return {key:proof[key]for key in ('command_id','kind','payload_sha256','actor')}
  try:
   self.client.action(job,'begin',token,fence);self._state(job,'started')
   with _runner_approval_command(job,kind,payload,claim.get('actor'),control=control):
    if kind=='candidate_review':result=native._candidate_approval_review_native(native.CandidateApprovalReviewRequest.model_validate(payload))
    elif kind=='candidate_confirm':result=native._candidate_approval_confirm_native(native.CandidateApprovalConfirmRequest.model_validate(payload))
    else:result=native._candidate_approval_revoke_native(native.CandidateApprovalRevokeRequest.model_validate(payload))
   snapshot={'job_id':job,'command':kind,'status':'done','result':result}
   control();sequence[0]+=1;state=self.client.action(job,'heartbeat',token,fence,sequence=sequence[0])
   if state['cancel_requested']:raise RunnerExecutionError('runner_cancelled')
   entries=self._approval_artifacts(job,token,fence,result)
   ack=self.client.action(job,'complete',token,fence,manifest=entries,public_snapshot=snapshot,outcome='done')
   if ack.get('acknowledged')is not True:raise RunnerExecutionError('runner_result_unacknowledged')
   self._state(job,'acknowledged',ack);return ack
  except HTTPException as error:
   # Native approval guards are pure local known refusals; no paid work or
   # original machine history is retried or rewritten by this completion.
   try:
    control();snapshot={'job_id':job,'command':kind,'status':'error','error_code':'runner_approval_refused','error':'Подтверждение отклонено штатной проверкой сохранённых данных'}
    ack=self.client.action(job,'complete',token,fence,manifest=[],public_snapshot=snapshot,outcome='error');self._state(job,'acknowledged',ack);return ack
   except BaseException:self._state(job,'uncertain');raise
  except BaseException:self._state(job,'uncertain');raise

 def _execute_document_command(self,claim,seal,envelope):
  """Run one document command and publish a fenced, immutable CONTROL result."""
  import asyncio
  from contextlib import ExitStack
  from io import BytesIO
  from zipfile import ZipFile,is_zipfile,BadZipFile
  from starlette.datastructures import UploadFile
  from .schemas import BuildRequest
  from .search.catalogue import CatalogueStoreError
  from .search.session import research_session
  native=self.native;job=claim['job_id'];token=claim['lease_token'];fence=claim['fence'];kind=envelope['kind'];payload=envelope['payload']
  with sqlite3.connect(self.path)as db:
   try:db.execute("INSERT INTO executions VALUES(?,?,'begin_pending',?,NULL)",(job,claim['input_sha256'],job))
   except sqlite3.IntegrityError:raise RunnerExecutionError('runner_execution_already_attempted')from None
  stop=threading.Event();lost=threading.Event();cancel=threading.Event();lock=threading.Lock();sequence=[0];worker=None
  pipeline_started=[False]
  snapshot={'job_id':job,'status':'running','step':'Распознавание'if kind=='parse'else'Сборка','progress':0,'log':[],'command':kind}
  def check():return lost.is_set()or cancel.is_set()or self.clock()>=claim['deadline']
  def heartbeat():
   while not stop.wait(self.heartbeat_seconds):
    try:
     with lock:
      sequence[0]+=1;r=self.client.action(job,'heartbeat',token,fence,sequence=sequence[0])
      if r['cancel_requested']:cancel.set()
      sequence[0]+=1;self.client.action(job,'checkpoint',token,fence,sequence=sequence[0],public_snapshot=snapshot)
    except Exception:lost.set();return
  try:
   self.client.action(job,'begin',token,fence);self._state(job,'started')
   worker=threading.Thread(target=heartbeat,daemon=True);worker.start()
   deadline=time.monotonic()+max(0,claim['deadline']-self.clock());artifacts=[];catalogue_build=None
   with research_session(deadline=deadline,cancelled=check):
    if check():raise RunnerExecutionError('runner_lease_lost')
    if kind=='parse':
     directory=native.UPLOAD_DIR/'runner_dispatch'/job
     if directory.exists():raise RunnerExecutionError('runner_input_namespace_exists')
     directory.mkdir(parents=True);files={'spec':[],'letter':[]}
     for entry in sorted(payload['sources'],key=lambda x:(x['kind'],x['index'])):
      if check():raise RunnerExecutionError('runner_lease_lost')
      raw=self.client.get_input(job,token,fence,entry)
      if len(raw)!=entry['bytes']or hashlib.sha256(raw).hexdigest()!=entry['sha256']:raise RunnerExecutionError('runner_input_changed')
      # Reject compressed bombs/path members BEFORE native DOCX/XLSX parsers.
      if entry['suffix']in {'.docx','.xlsx','.xlsm'}:
       if not is_zipfile(BytesIO(raw)):raise RunnerExecutionError('runner_container_invalid')
       with ZipFile(BytesIO(raw))as z:
        infos=z.infolist()
        if len(infos)>4096 or sum(x.file_size for x in infos)>MAX_TOTAL or any(x.flag_bits&1 or x.file_size>MAX_ARTIFACT or x.file_size>max(1024*1024,x.compress_size*200)or Path(x.filename).is_absolute()or '..'in Path(x.filename).parts for x in infos):raise RunnerExecutionError('runner_container_expansion_denied')
      files[entry['kind']].append(UploadFile(filename=entry['filename'],file=BytesIO(raw)))
     response=asyncio.run(native._parse_native(payload['object_name'],payload['discipline'],payload['unique_names'],files['spec'],files['letter'],_start_research=False,_job_dir=directory))
     result=response.model_dump(mode='json')
     snapshot.update(result=result,source_documents=[dict(x,url=f'/runner-inputs/{job}/{x["sha256"]}')for x in payload['sources']],status='done',progress=1)
    else:
     req=BuildRequest.model_validate(payload)
     # Source evidence is path-bound on the SAME persistent runner volume.
     def before_pipeline(guard):
      """Retain the private catalogue fence only for this execution and check the claim."""
      nonlocal catalogue_build
      if check():raise RunnerExecutionError('runner_lease_lost')
      pipeline_started[0]=True
      catalogue_build=guard
     result=native._build_native(req,_synchronous=True,_before_pipeline=before_pipeline)
     state=native.JOBS[result['job_id']]
     snapshot.update(status=state.status,step=state.step,progress=state.progress,log=state.log[-50:],error=state.error,coverage_warnings=state.coverage_warnings,outputs=list(state.outputs),output_names={})
     if state.status=='done':
      for output,path in state.outputs.items():
       path=Path(path)
       root=native.OUTPUT_DIR.resolve()
       if path.is_symlink()or not path.resolve().is_relative_to(root)or not path.is_file()or path.stat().st_size>MAX_ARTIFACT:raise RunnerExecutionError('runner_output_invalid')
       name=output+path.suffix.lower();mime={'.xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','.pdf':'application/pdf','.zip':'application/zip'}.get(path.suffix.lower())
       if not mime:raise RunnerExecutionError('runner_output_type_invalid')
       artifacts.append((name,mime,path.read_bytes()));snapshot['output_names'][output]=name
   if check():raise RunnerExecutionError('runner_lease_lost')
   entries=manifest([dict(name=n,content_type=m,bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())for n,m,raw in artifacts])
   for e,(_,_,raw)in zip(entries,artifacts):
    if check():raise RunnerExecutionError('runner_lease_lost')
    self.client.put_artifact(job,token,fence,e,raw)
   stop.set();worker.join(timeout=12)
   if worker.is_alive()or check():raise RunnerExecutionError('runner_lease_lost')
   with lock:
    sequence[0]+=1;r=self.client.action(job,'heartbeat',token,fence,sequence=sequence[0])
    if r['cancel_requested']:raise RunnerExecutionError('runner_cancelled')
    outcome=snapshot['status']if snapshot['status']in {'done','error','cancelled'}else'uncertain'
    with ExitStack() as publication:
     if catalogue_build is not None and outcome=='done':
      try:publication.enter_context(catalogue_build.publication())
      except CatalogueStoreError:
       entries=[];outcome='error'
       snapshot.update(status='error',outputs=[],output_names={},log=[],
                       error_code='runner_build_catalogue_changed',
                       error='Состояние каталога изменилось до публикации документов')
     if check():raise RunnerExecutionError('runner_lease_lost')
     ack=self.client.action(job,'complete',token,fence,manifest=entries,public_snapshot=snapshot,outcome=outcome)
   if ack.get('acknowledged')is not True:raise RunnerExecutionError('runner_result_unacknowledged')
   self._state(job,'acknowledged',ack);return ack
  except BaseException as error:
   from fastapi import HTTPException
   # Only a proved pure native build preflight refusal is a known outcome.
   # No parsing/provider/pipeline exception is converted to this receipt.
   if kind=='build' and not pipeline_started[0] and isinstance(error,HTTPException) and 400<=error.status_code<500 and not check():
    stop.set()
    if worker:worker.join(timeout=12)
    if (worker and worker.is_alive())or check():
     self._state(job,'uncertain');raise
    try:
     with lock:
      sequence[0]+=1;control=self.client.action(job,'heartbeat',token,fence,sequence=sequence[0])
      if control['cancel_requested']or check():raise RunnerExecutionError('runner_lease_lost')
      refusal={'job_id':job,'command':kind,'status':'error','error_code':'runner_build_validation_refused','error':'Сборка отклонена штатными проверками входных данных','outputs':[],'output_names':{},'preflight_refused':True}
      diagnostic = _build_refusal_diagnostic(error, payload['positions'])
      if diagnostic is not None:
       refusal['build_preflight_diagnostic'] = diagnostic
       refusal['error'] = _build_refusal_message(diagnostic)
      ack=self.client.action(job,'complete',token,fence,manifest=[],public_snapshot=refusal,outcome='error')
      if ack.get('acknowledged')is not True:raise RunnerExecutionError('runner_result_unacknowledged')
     self._state(job,'acknowledged',ack);return ack
    except BaseException:
     self._state(job,'uncertain');lost.set();raise
   self._state(job,'uncertain');lost.set();raise
  finally:
   stop.set()
   if worker:worker.join(timeout=12)


def main():
 """One bounded runner dispatch; external supervisor may poll only for NEW work."""
 from . import app as native
 from .config import settings,OUTPUT_DIR
 if getattr(settings,'execution_mode','local')!='remote'or settings.runner_role!='executor':raise RunnerExecutionError('runner_executor_mode_required')
 client=HTTPControl(settings.runner_control_origin,settings.runner_username,settings.runner_password.get_secret_value())
 return NativeResearchRunner(OUTPUT_DIR/'runner_dispatch',client,native).run_once()

if __name__=='__main__':main()
