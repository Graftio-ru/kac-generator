"""Control-owned durable dispatch; native catalogue is owned ONLY by runner.

STARTED uncertainty is terminal for automatic dispatch. Lease loss is never
proof that paid work stopped. Queue and publication use separate control data.
"""
import hashlib,json,os,re,secrets,sqlite3,time,uuid
from contextlib import closing,contextmanager
from datetime import datetime, timezone
from pathlib import Path
from .runner_protocol import bounded,canonical,digest,identifier,manifest,public_snapshot,MAX_ARTIFACT,command,CATALOGUE_ADMISSION_REPORT
from .runner_protocol import MODEL_STOP_REPORT, catalogue_admission_stop_valid, model_stop_report_reason
from .runner_protocol import SUPPLIER_HOLD_REPORT, supplier_hold_report_valid
from .runner_protocol import CATALOGUE_PRICE_REFRESH, CATALOGUE_REFRESH_ACTOR, PriceRefreshTarget, has_refresh_progress, SELECTED_CARD_PHOTO
from .runner_protocol import ORDINARY_CARD_CHECKPOINTS, ordinary_card_checkpoints
class DispatchError(ValueError):pass

SCHEDULED_REFRESH_PREFIX = 'scheduled-price-refresh-'
SCHEDULED_HANDOFF_SECONDS = 300


def scheduled_refresh_minute(scheduled_at: str, work_seconds: int) -> float:
 """Validate the scheduler input and return an exact UTC-minute epoch."""
 if type(scheduled_at) is not str or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z', scheduled_at):
  raise DispatchError('service_refresh_occurrence_invalid')
 try:
  occurrence = datetime.strptime(scheduled_at,'%Y-%m-%dT%H:%MZ').replace(tzinfo=timezone.utc).timestamp()
 except ValueError:
  raise DispatchError('service_refresh_occurrence_invalid') from None
 if type(work_seconds) is not int or not 1<=work_seconds<=1800:
  raise DispatchError('service_refresh_budget_invalid')
 return occurrence


class RunnerControl:
 def __init__(self,root,source_seal,*,clock=time.time,lease_seconds=30):
  """Open the control store and initialize its SQLite schema transactionally.

  A valid source seal binds claims and drain proof. Existing dispatch rows,
  lifecycle state and saved results retain their values on schema upgrade.
  """
  self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True);self.path=self.root/'dispatch.sqlite3';self.clock=clock;self.seal=source_seal;self.lease_seconds=lease_seconds
  if not re.fullmatch('[a-f0-9]{64}',source_seal):raise DispatchError('runner_source_seal_required')
  with self.tx()as db:
   db.execute('CREATE TABLE IF NOT EXISTS dispatch(id TEXT PRIMARY KEY,request_key TEXT UNIQUE,request_sha TEXT,input TEXT,actor TEXT,state TEXT,runner TEXT,token TEXT,fence INTEGER DEFAULT 0,lease REAL,deadline REAL,cancel INTEGER DEFAULT 0,sequence INTEGER DEFAULT -1,snapshot TEXT,manifest TEXT,outcome TEXT,source_seal TEXT NOT NULL)')
   db.execute('CREATE TABLE IF NOT EXISTS lifecycle(singleton INTEGER PRIMARY KEY CHECK(singleton=1),vm TEXT,phase TEXT,action TEXT,request TEXT,generation INTEGER,intent TEXT)')
   db.execute("INSERT OR IGNORE INTO lifecycle VALUES(1,'','READY','','',0,'')")
   db.execute('CREATE TABLE IF NOT EXISTS runner_drained_work(job TEXT PRIMARY KEY,fence INTEGER NOT NULL)')
   db.execute('CREATE TABLE IF NOT EXISTS runner_renewals(job TEXT PRIMARY KEY,fence INTEGER NOT NULL,sequence INTEGER NOT NULL)')
   db.execute("""CREATE TABLE IF NOT EXISTS scheduled_refresh_skips(
                 request_key TEXT PRIMARY KEY, reason TEXT NOT NULL CHECK(reason IN ('busy','stale')))""")
   db.execute("CREATE TABLE IF NOT EXISTS runner_lease_reports(job TEXT PRIMARY KEY,fence INTEGER NOT NULL,sequence INTEGER NOT NULL,status TEXT NOT NULL CHECK(status IN ('ready','unavailable')))")
   db.execute("""CREATE TABLE IF NOT EXISTS runner_capture_sources(
       object_key TEXT PRIMARY KEY, job TEXT NOT NULL, operation TEXT NOT NULL, sha256 TEXT NOT NULL,
       size INTEGER NOT NULL, filename TEXT NOT NULL, status TEXT NOT NULL, available REAL NOT NULL, attempts INTEGER NOT NULL, UNIQUE(job, operation))""")
   db.execute('CREATE INDEX IF NOT EXISTS runner_capture_ready ON runner_capture_sources (status, available)')
   db.execute('CREATE TABLE IF NOT EXISTS artifacts(job TEXT,name TEXT,payload TEXT,PRIMARY KEY(job,name))')
   db.execute('CREATE TABLE IF NOT EXISTS approval_recoveries(job TEXT PRIMARY KEY,token TEXT,original_state TEXT,original_outcome TEXT,original_fence INTEGER,original_token TEXT,input_sha TEXT,source_seal TEXT,status TEXT,receipt_sha TEXT)')
 @contextmanager
 def tx(self):
  db=sqlite3.connect(self.path,timeout=10);db.row_factory=sqlite3.Row
  try:db.execute('BEGIN IMMEDIATE');yield db;db.commit()
  except BaseException:db.rollback();raise
  finally:db.close()
 def _expire(self,db,*,now=None):
  """Hold uncertain execution and close expired never-claimed scheduled work."""
  # Claimed-but-not-started is held too: conservative no automatic reissue.
  now = self.clock() if now is None else now
  db.execute("UPDATE dispatch SET state='uncertain',outcome='runner_lease_lost' WHERE state IN ('claimed','started') AND (lease<=? OR deadline<=?)",(now,now))
  db.execute("""UPDATE dispatch SET state='cancelled',cancel=1,outcome='scheduled_refresh_handoff_expired',
                snapshot=json_object('job_id',id,'status','cancelled','error_code','scheduled_refresh_handoff_expired')
                WHERE state='queued' AND actor=? AND deadline<=?""",(CATALOGUE_REFRESH_ACTOR,now))
 def enqueue(self,value,key,actor,*,work_seconds=1800):
  """Enqueue an ordinary command without access to the reserved service actor or kind."""
  return self._enqueue(value,key,actor,work_seconds=work_seconds,service=False)
 def enqueue_explicit_point_photo(self, selection, key, actor, *, parents, reason):
  """Reconcile the stable human request under the queue lock before minting one point authority."""
  from .runner_protocol import selected_card_photo_payload
  from .search.known_capture_intent import issue_point_authority, point_photo_request

  selected_card_photo_payload(selection)
  if (type(parents) is not list or not 1<=len(parents)<=4096
      or any(type(parent) is not str or re.fullmatch('[a-f0-9]{32}',parent) is None for parent in parents)
      or len(set(parents))!=len(parents)):
   raise DispatchError('selected_card_parents_invalid')
  if type(reason) is not str or not 1<=len(reason.strip())<=512 or any(ord(char)<32 for char in reason):
   raise DispatchError('selected_card_authority_reason_invalid')
  if (type(key) is not str or re.fullmatch('[A-Za-z0-9_-]{16,128}',key) is None
      or key.startswith(SCHEDULED_REFRESH_PREFIX)):
   raise DispatchError('idempotency_key_required')
  request=bounded(dict(selection,parent_pending_ids=sorted(parents),reason=reason.strip()))
  with self.tx() as db:
   old=db.execute('SELECT id,actor,input,request_sha,source_seal FROM dispatch WHERE request_key=?',(key,)).fetchone()
   if old:
    envelope=json.loads(old['input'])
    if (old['actor']!=actor or envelope.get('kind')!=SELECTED_CARD_PHOTO
        or 'authorization' not in envelope.get('payload',{}) or digest(envelope)!=old['request_sha']
        or digest(point_photo_request(envelope['payload']))!=digest(request)):
     raise DispatchError('idempotency_conflict')
    authority=envelope['payload']['authorization']
    if authority['actor']!=actor or authority['source_seal']!=old['source_seal']:
     raise DispatchError('idempotency_conflict')
    job=old['id']
   else:
    payload=issue_point_authority(request,actor=actor,seal=self.seal,now=self.clock())
    envelope=command(bounded(dict(version=1,kind=SELECTED_CARD_PHOTO,payload=payload)))
    job=self._insert_manual(db,envelope,key,actor,digest(envelope),1800)
    authority=payload['authorization']
  return dict(job_id=job,grant_id=authority['grant_id'],operation_id=authority['captures'][0]['new_operation_id'])

 def _insert_manual(self,db,value,key,actor,sha,work_seconds):
  """Insert a manual dispatch under the caller's key lock; its work clock starts on claim."""
  job=uuid.uuid4().hex[:12]
  db.execute("INSERT INTO dispatch(id,request_key,request_sha,input,actor,state,outcome,source_seal)VALUES(?,?,?,?,?,'queued',?,?)",
             (job,key,sha,canonical(value).decode(),actor,str(work_seconds),self.seal))
  return job

 def enqueue_price_refresh(self, key: str, *, work_seconds: int, canary: bool = False,
                           target: PriceRefreshTarget | None = None, network_diagnostic: bool = False) -> str:
  """Queue a private refresh; diagnostics require an explicit pinned one-card canary."""
  if type(canary) is not bool or (target is not None and not canary):
   raise DispatchError('runner_price_refresh_payload_invalid')
  if type(network_diagnostic) is not bool or (network_diagnostic and (not canary or target is None)):
   raise DispatchError('runner_price_refresh_payload_invalid')
  payload: dict[str, object] = {'canary': True} if canary else {}
  if target is not None:
   payload['target'] = target
  if network_diagnostic:
   payload['network_diagnostic'] = True
  value = {'version': 1, 'kind': CATALOGUE_PRICE_REFRESH, 'payload': payload}
  return self._enqueue(value,key,CATALOGUE_REFRESH_ACTOR,work_seconds=work_seconds,service=True)

 def enqueue_scheduled_refresh(self, scheduled_at: str, *, work_seconds: int) -> dict:
  """Decide one UTC occurrence under the queue lock and return its stable admission receipt.

  Busy and stale slots are recorded terminally. An unseen future slot is refused
  without reserving it. Queue expiry runs from the scheduled minute, while the
  accepted work budget still starts at claim.
  """
  occurrence = scheduled_refresh_minute(scheduled_at,work_seconds)
  key = SCHEDULED_REFRESH_PREFIX + scheduled_at.replace(':','')
  value = {'version':1,'kind':CATALOGUE_PRICE_REFRESH,'payload':{'scheduled':True}}
  sha = digest(value)
  with self.tx() as db:
   old = db.execute('SELECT id,actor,request_sha FROM dispatch WHERE request_key=?',(key,)).fetchone()
   if old:
    legacy_sha = digest(dict(value,payload={}))
    if old['request_sha'] not in {sha,legacy_sha} or old['actor']!=CATALOGUE_REFRESH_ACTOR:
     raise DispatchError('idempotency_conflict')
    return {'job_id':old['id']}
   skipped = db.execute('SELECT reason FROM scheduled_refresh_skips WHERE request_key=?',(key,)).fetchone()
   if skipped:
    return {'status':'skipped','reason':skipped['reason']}
   now = self.clock()
   if now < occurrence:
    raise DispatchError('service_refresh_occurrence_in_future')
   if now >= occurrence+60:
    db.execute("INSERT INTO scheduled_refresh_skips VALUES (?,'stale')",(key,))
    return {'status':'skipped','reason':'stale'}
   self._expire(db,now=now)
   phase = db.execute('SELECT phase FROM lifecycle').fetchone()[0]
   active = db.execute("SELECT 1 FROM dispatch WHERE state IN ('queued','claimed','started','uncertain') LIMIT 1").fetchone()
   if active or phase not in {'READY','RUNNING','STOPPED'}:
    db.execute("INSERT INTO scheduled_refresh_skips VALUES (?,'busy')",(key,))
    return {'status':'skipped','reason':'busy'}
   job = uuid.uuid4().hex[:12]
   db.execute("""INSERT INTO dispatch(id,request_key,request_sha,input,actor,state,deadline,outcome,source_seal)
                 VALUES(?,?,?,?,?,'queued',?,?,?)""",
              (job,key,sha,canonical(value).decode(),CATALOGUE_REFRESH_ACTOR,occurrence+SCHEDULED_HANDOFF_SECONDS,str(work_seconds),self.seal))
   return {'job_id':job}
 def _enqueue(self,value,key,actor,*,work_seconds,service):
  """Validate ordinary/manual admission and preserve prior idempotency receipts."""
  value=bounded(value);envelope=command(value)
  if envelope['kind']=='ordinary_card_reconciliation':raise DispatchError('ordinary_card_sealed_intake_required')
  price_refresh = envelope['kind'] == CATALOGUE_PRICE_REFRESH
  service_actor = actor == CATALOGUE_REFRESH_ACTOR
  if price_refresh != service or service_actor != service:
   raise DispatchError('runner_service_command_refused')
  if envelope['kind']==SELECTED_CARD_PHOTO and 'authorization' in envelope['payload']:
   raise DispatchError('runner_explicit_point_photo_requires_sealed_intake')
  if type(key)is not str or not re.fullmatch('[A-Za-z0-9_-]{16,128}',key):raise DispatchError('idempotency_key_required')
  if type(work_seconds)is not int or not 1<=work_seconds<=1800:raise DispatchError('runner_deadline_invalid')
  sha=digest(value)
  with self.tx()as db:
   old=db.execute('SELECT * FROM dispatch WHERE request_key=?',(key,)).fetchone()
   if old:
    if old['request_sha']!=sha or old['actor']!=actor:raise DispatchError('idempotency_conflict')
    return old['id']
   if key.startswith(SCHEDULED_REFRESH_PREFIX):
    raise DispatchError('scheduled_refresh_key_reserved')
   return self._insert_manual(db,value,key,actor,sha,work_seconds)
 def claim(self,runner_id,source_seal):
  """Claim ordinary FIFO work first, then a still-current scheduled refresh."""
  if source_seal!=self.seal:raise DispatchError('runner_source_mismatch')
  if type(runner_id)is not str or not re.fullmatch('[A-Za-z0-9_-]{1,64}',runner_id):raise DispatchError('runner_identity_invalid')
  with self.tx()as db:
   self._expire(db);phase=db.execute('SELECT phase FROM lifecycle').fetchone()[0]
   if phase!='RUNNING' or self._power_blockers(db)[0]:return None
   # Only newer scheduled rows carry a handoff deadline while still queued.
   row=db.execute("""SELECT * FROM dispatch WHERE state='queued'
                    ORDER BY CASE WHEN actor=? AND deadline IS NOT NULL THEN 1 ELSE 0 END,rowid
                    LIMIT 1""",(CATALOGUE_REFRESH_ACTOR,)).fetchone()
   if not row:return None
   now = self.clock()
   if row['actor']==CATALOGUE_REFRESH_ACTOR and row['deadline'] is not None and row['deadline']<=now:
    self._expire(db,now=now)
    return None
   if row['source_seal']!=self.seal:
    # Never-started old source is a definite refusal, not an unknown execution.
    # Preserve immutable input/actor/seal and all ownership fields; do not adopt it.
    snapshot={'job_id':row['id'],'status':'error','error_code':'runner_queued_source_changed','error':'Задание не запускалось: версия расчёта изменилась. Создайте новое задание.','outputs':[],'source_refused_before_claim':True,'requested_work_seconds':int(row['outcome'])}
    db.execute("UPDATE dispatch SET state='error',snapshot=?,manifest='[]',outcome='runner_queued_source_changed' WHERE id=? AND state='queued'",(canonical(snapshot).decode(),row['id']))
    return None  # One bounded refusal per tick; the next current job remains queued.
   token=secrets.token_hex(32);fence=row['fence']+1;deadline=now+int(row['outcome']);lease=min(deadline,now+self.lease_seconds)
   db.execute("UPDATE dispatch SET state='claimed',runner=?,token=?,fence=?,lease=?,deadline=?,outcome=NULL WHERE id=?",(runner_id,token,fence,lease,deadline,row['id']))
   return dict(job_id=row['id'],lease_token=token,fence=fence,input_sha256=row['request_sha'],request=json.loads(row['input']),deadline=deadline,source_seal=self.seal,actor=row['actor'])
 def _owned(self,db,job,token,fence,*,compact=False):
  """Check the live fence, optionally avoiding the stored request and snapshot blobs."""
  identifier(job);self._expire(db)
  fields='state,token,fence,lease,deadline,cancel,sequence' if compact else '*'
  row=db.execute(f'SELECT {fields} FROM dispatch WHERE id=?',(job,)).fetchone()
  if not row or type(fence)is not int or fence!=row['fence']or type(token)is not str or not secrets.compare_digest(token,row['token']or'')or row['state']not in {'claimed','started'}:
   db.commit()  # Persist lease expiry even when the rejected operation raises.
   raise DispatchError('runner_fence_lost')
  return row
 def begin(self,job,token,fence):
  """Extend begin acknowledgement with the persisted input digest for the private refresh lane."""
  with self.tx()as db:
   row=self._owned(db,job,token,fence)
   if row['cancel']:raise DispatchError('runner_cancelled')
   db.execute("UPDATE dispatch SET state='started' WHERE id=?",(job,))
   receipt = {'started':True,'deadline':row['deadline']}
   if row['actor'] == CATALOGUE_REFRESH_ACTOR:
    receipt['input_sha256'] = row['request_sha']
   return receipt
 def approval_authority(self,job,token,fence):
  with self.tx()as db:
   row=self._owned(db,job,token,fence)
   if row['state']!='started'or row['cancel']or row['source_seal']!=self.seal:raise DispatchError('runner_approval_authority_lost')
   envelope=command(json.loads(row['input']))
   if not envelope['kind'].startswith('candidate_')or digest(json.loads(row['input']))!=row['request_sha']:raise DispatchError('runner_approval_command_changed')
   return {'command_id':job,'kind':envelope['kind'],'payload_sha256':digest(envelope['payload']),'actor':row['actor'],'source_seal':row['source_seal'],'input_sha256':row['request_sha']}
 def approval_recovery_claim(self,source_seal):
  if source_seal!=self.seal:raise DispatchError('runner_source_mismatch')
  with self.tx()as db:
   self._expire(db)
   if db.execute("SELECT phase FROM lifecycle").fetchone()[0]!='RUNNING':return None
   for row in db.execute("SELECT * FROM dispatch WHERE state='uncertain' AND cancel=0 AND source_seal=? ORDER BY rowid",(self.seal,)):
    envelope=command(json.loads(row['input']))
    if envelope['kind']not in {'candidate_confirm','candidate_revoke'}:continue
    old=db.execute('SELECT * FROM approval_recoveries WHERE job=?',(row['id'],)).fetchone()
    if old and old['status']!='pending':continue
    if not old:
     token=secrets.token_hex(32)
     db.execute("INSERT INTO approval_recoveries VALUES(?,?,?,?,?,?,?,?,'pending',NULL)",(row['id'],token,row['state'],row['outcome'],row['fence'],row['token'],row['request_sha'],row['source_seal']))
    else:token=old['token']
    return dict(job_id=row['id'],recovery_token=token,request=envelope,input_sha256=row['request_sha'],source_seal=row['source_seal'],actor=row['actor'])
   return None
 def _approval_recovery(self,db,job,token):
  identifier(job);r=db.execute('SELECT * FROM dispatch WHERE id=?',(job,)).fetchone();g=db.execute('SELECT * FROM approval_recoveries WHERE job=?',(job,)).fetchone()
  if not r or not g or type(token)is not str or not secrets.compare_digest(token,g['token'])or g['status']!='pending'or r['state']!='uncertain'or r['cancel']or r['fence']!=g['original_fence']or r['token']!=g['original_token']or r['request_sha']!=g['input_sha']or r['source_seal']!=g['source_seal']or r['source_seal']!=self.seal:raise DispatchError('runner_receipt_recovery_lost')
  envelope=command(json.loads(r['input']))
  if envelope['kind']not in {'candidate_confirm','candidate_revoke'}or digest(json.loads(r['input']))!=r['request_sha']:raise DispatchError('runner_receipt_recovery_changed')
  return r,envelope
 def approval_recovery_authority(self,job,token):
  with self.tx()as db:
   r,e=self._approval_recovery(db,job,token)
   return dict(command_id=job,kind=e['kind'],payload_sha256=digest(e['payload']),actor=r['actor'],source_seal=r['source_seal'],input_sha256=r['request_sha'])
 def approval_recovery_complete(self,job,token,snapshot,receipt_sha):
  """Republish approval evidence without accepting terminal price-refresh fields."""
  if has_refresh_progress(snapshot):raise DispatchError('runner_refresh_progress_terminal_only')
  if type(snapshot) is dict and ('network_diagnostic' in snapshot or type(snapshot.get('canary')) is dict and 'network_diagnostic' in snapshot['canary']):
   raise DispatchError('runner_network_diagnostic_terminal_only')
  if type(receipt_sha)is not str or not re.fullmatch('[a-f0-9]{64}',receipt_sha)or type(snapshot)is not dict or snapshot.get('status')!='done':raise DispatchError('runner_receipt_recovery_invalid')
  with self.tx()as db:
   r,e=self._approval_recovery(db,job,token)
   entries=[json.loads(x[0])for x in db.execute('SELECT payload FROM artifacts WHERE job=?',(job,))]
   manifest(entries)
   for entry in entries:
    path=self.root/'artifacts'/job/entry['sha256']
    if path.is_symlink()or not path.is_file()or path.stat().st_size!=entry['bytes']or hashlib.sha256(path.read_bytes()).hexdigest()!=entry['sha256']:raise DispatchError('runner_artifact_missing')
   snap=public_snapshot(snapshot,job,entries)
   if snap.get('command')!=e['kind']or snap.get('receipt_sha256')!=receipt_sha:raise DispatchError('runner_receipt_recovery_changed')
   snap['receipt_only_recovery']=True
   # Preserve original uncertainty/token/fence in immutable recovery audit; no
   # lease renewal, begin, claim or native command re-execution occurs here.
   db.execute("UPDATE dispatch SET state='done',snapshot=?,manifest=?,outcome='receipt_republished' WHERE id=? AND state='uncertain'",(canonical(snap).decode(),canonical(entries).decode(),job))
   db.execute("UPDATE approval_recoveries SET status='published',receipt_sha=? WHERE job=?",(receipt_sha,job))
   return {'acknowledged':True,'state':'done'}
 def approval_recovery_missing(self,job,token):
  with self.tx()as db:
   self._approval_recovery(db,job,token);db.execute("UPDATE approval_recoveries SET status='blocked' WHERE job=?",(job,))
   return {'blocked':True}
 def supplier_methods(self,job,token,fence,report=None):
  from .supplier_methods import store,MethodInvalid
  with self.tx()as db:
   row=self._owned(db,job,token,fence)
   if row['cancel']or row['source_seal']!=self.seal:raise DispatchError('runner_method_authority_lost')
   native=store()
   if report is not None:
    if type(report)is not dict or set(report)!={'host','method','revision','cause','status'}:raise DispatchError('runner_method_report_invalid')
    try:return native.fail(**report)
    except MethodInvalid as error:raise DispatchError(str(error))from None
   return native.snapshot()
 def heartbeat(self,job,token,fence,sequence):
  """Renew the exact fence and report the granted lease to the private price runner."""
  with self.tx()as db:
   row=self._owned(db,job,token,fence)
   if type(sequence)is not int or sequence<=row['sequence']:raise DispatchError('runner_sequence_invalid')
   now=self.clock()
   if row['actor']==CATALOGUE_REFRESH_ACTOR and row['lease']<=now:
    raise DispatchError('runner_fence_lost')
   lease_until=min(row['deadline'],now+self.lease_seconds)
   db.execute('UPDATE dispatch SET sequence=?,lease=? WHERE id=?',(sequence,lease_until,job))
   reply={'cancel_requested':bool(row['cancel']),'deadline':row['deadline'],'owned':True}
   if row['actor']==CATALOGUE_REFRESH_ACTOR or json.loads(row['input']).get('kind')==SELECTED_CARD_PHOTO:
    reply.update(lease_until=lease_until,lease_remaining=lease_until-now)
   return reply
 def renew(self,job,token,fence,sequence):
  """Extend live ownership using a sequence independent of progress publication."""
  with self.tx()as db:
   row=self._owned(db,job,token,fence,compact=True)
   previous=db.execute('SELECT sequence FROM runner_renewals WHERE job=? AND fence=?',(job,fence)).fetchone()
   if previous is None:
    request=db.execute('SELECT input FROM dispatch WHERE id=?',(job,)).fetchone()
    if command(json.loads(request['input']))['kind']!='research':raise DispatchError('runner_renewal_scope_invalid')
   if row['state']!='started' or type(sequence)is not int or not 1<=sequence<2**63 or (previous and sequence<=previous['sequence']):
    raise DispatchError('runner_sequence_invalid')
   db.execute('INSERT OR REPLACE INTO runner_renewals(job,fence,sequence) VALUES(?,?,?)',(job,fence,sequence))
   db.execute('UPDATE dispatch SET lease=? WHERE id=?',(min(row['deadline'],self.clock()+self.lease_seconds),job))
   return {'cancel_requested':bool(row['cancel']),'deadline':row['deadline'],'owned':True}
 def checkpoint(self,job,token,fence,sequence,snapshot,*,renew_lease=True):
  """Commit ordered nonterminal data; only legacy callers renew here."""
  if type(renew_lease)is not bool:raise DispatchError('runner_checkpoint_mode_invalid')
  if has_refresh_progress(snapshot):raise DispatchError('runner_refresh_progress_terminal_only')
  if type(snapshot) is dict and ('network_diagnostic' in snapshot or type(snapshot.get('canary')) is dict and 'network_diagnostic' in snapshot['canary']):
   raise DispatchError('runner_network_diagnostic_terminal_only')
  trusted=public_snapshot(snapshot,job)
  raw=canonical(trusted).decode()
  with self.tx()as db:
   row=self._owned(db,job,token,fence,compact=True)
   if row['state']!='started'or type(sequence)is not int or sequence<=row['sequence']:raise DispatchError('runner_sequence_invalid')
   if db.execute("SELECT json_extract(input,'$.kind') FROM dispatch WHERE id=?",(job,)).fetchone()[0]=='ordinary_card_reconciliation':
    raise DispatchError('ordinary_card_terminal_only')
   if ORDINARY_CARD_CHECKPOINTS in trusted:
    request=db.execute('SELECT input,snapshot FROM dispatch WHERE id=?',(job,)).fetchone()
    ordinary_card_checkpoints(trusted,command(json.loads(request['input'])),fence,
                              previous=json.loads(request['snapshot']) if request['snapshot'] else None)
   if renew_lease or snapshot.get('command') == SELECTED_CARD_PHOTO:
    request=db.execute('SELECT input,snapshot FROM dispatch WHERE id=?',(job,)).fetchone()
    if snapshot.get('command') == SELECTED_CARD_PHOTO or json.loads(request['input']).get('kind')==SELECTED_CARD_PHOTO:
     self._selected_photo_receipt(request,snapshot,job)
   lease=min(row['deadline'],self.clock()+self.lease_seconds) if renew_lease else row['lease']
   db.execute('UPDATE dispatch SET sequence=?,snapshot=?,lease=? WHERE id=?',(sequence,raw,lease,job))
   return {'persisted':True,'cancel_requested':bool(row['cancel'])}
 def _selected_photo_receipt(self, request, snapshot, job, *, terminal=False):
  """Verify the exact point receipt without authorizing supplier work or accepting a different operation."""
  from .selected_card_photo_receipt import require_receipt

  try:
   envelope=command(json.loads(request['input']))
   if envelope['kind']!=SELECTED_CARD_PHOTO or snapshot.get('command')!=SELECTED_CARD_PHOTO:
    raise ValueError('selected_card_receipt_command_invalid')
   value=require_receipt(envelope,snapshot,job,terminal=True)
   prior=json.loads(request['snapshot']) if request['snapshot'] else None
   previous=require_receipt(envelope,prior,job) if prior is not None else None
   if previous and previous['operation_id'] is not None and value['operation_id']!=previous['operation_id']:
    raise ValueError('selected_card_operation_changed')
   if 'photo_check' in value and (previous is None or previous['operation_id'] != value['operation_id']):
    raise ValueError('selected_card_photo_check_unacknowledged')
   if terminal and (not prior or previous!=value or value['reason_code'] in {'awaiting_admission','transport_outcome_unknown'}):
    raise ValueError('selected_card_terminal_checkpoint_invalid')
  except (ValueError,TypeError,KeyError):
   raise DispatchError('runner_selected_card_receipt_invalid') from None
 def check_capture_source_owner(self, job, token, fence):
  """Reject stale or non-research senders before CONTROL spends time on their bytes."""
  with self.tx() as db:
   self._capture_source_owner(db, job, token, fence)

 def _capture_source_owner(self, db, job, token, fence):
  """Require an uncancelled, active research dispatch inside the caller transaction."""
  row = self._owned(db, job, token, fence, compact=True)
  if row['state'] != 'started' or row['cancel']:
   raise DispatchError('runner_capture_not_owned')
  # enqueue validates both normalized envelopes and the older plain research input.
  kind = db.execute("SELECT COALESCE(json_extract(input, '$.kind'), 'research') FROM dispatch WHERE id=?",
                    (job,)).fetchone()[0]
  if kind != 'research':
   raise DispatchError('runner_capture_scope_invalid')

 def register_capture_source(self, job, token, fence, operation, key, checksum, size, filename, *, limit):
  """Register already-synced private bytes in a short live-fence transaction."""
  with self.tx() as db:
   self._capture_source_owner(db, job, token, fence)
   existing = db.execute('SELECT object_key, sha256, size, status FROM runner_capture_sources WHERE job=? AND operation=?',
                         (job, operation)).fetchone()
   if existing:
    if existing['status'] == 'spool_irrecoverable':
     raise DispatchError('runner_capture_spool_lost')
    if existing['object_key'] != key or existing['sha256'] != checksum or existing['size'] != size:
     raise DispatchError('runner_capture_conflict')
    return False
   count = db.execute("SELECT count(*) FROM runner_capture_sources WHERE status NOT IN ('stored','spool_irrecoverable')").fetchone()[0]
   if count >= limit:
    raise DispatchError('runner_capture_spool_full')
   db.execute("INSERT INTO runner_capture_sources VALUES (?,?,?,?,?,?,'accepted',0,0)",
              (key, job, operation, checksum, size, filename))
   return True

 def next_capture_source(self, now):
  """Return one ready job-independent archive; the single CONTROL worker owns upload."""
  with closing(sqlite3.connect(self.path, timeout=2)) as db:
   db.row_factory = sqlite3.Row
   row = db.execute("SELECT * FROM runner_capture_sources WHERE status NOT IN ('stored','spool_irrecoverable') AND available <= ? ORDER BY available, rowid LIMIT 1",
                    (now,)).fetchone()
   return dict(row) if row else None

 def defer_capture_source(self, key, available, status):
  """Retain bytes while recording a bounded retry time without altering dispatch."""
  with self.tx() as db:
   db.execute("UPDATE runner_capture_sources SET status=?, available=?, attempts=attempts+1 WHERE object_key=? AND status != 'stored'",
              (status, available, key))

 def lose_capture_source(self, key):
  """Close a missing or corrupt blob without claiming that S3 received it."""
  with self.tx() as db:
   db.execute("UPDATE runner_capture_sources SET status='spool_irrecoverable' WHERE object_key=? AND status != 'stored'",
              (key,))

 def finish_capture_source(self, key):
  """Record confirmed object availability before the worker releases local bytes."""
  with self.tx() as db:
   db.execute("UPDATE runner_capture_sources SET status='stored' WHERE object_key=?", (key,))

 def capture_source_status(self, job, operation):
  """Expose status and content identity for one operation without returning raw or paths."""
  identifier(job)
  if not re.fullmatch(r'[a-f0-9]{32}', operation):
   raise DispatchError('runner_capture_operation_invalid')
  with closing(sqlite3.connect(self.path, timeout=2)) as db:
   db.row_factory = sqlite3.Row
   row = db.execute("SELECT object_key, sha256, size, status FROM runner_capture_sources WHERE job=? AND operation=?",
                    (job, operation)).fetchone()
   return dict(row) if row else {'status': 'not_accepted'}

 def capture_spool_filenames(self):
  """Return the bounded set of live blobs protected from startup cleanup."""
  with closing(sqlite3.connect(self.path, timeout=2)) as db:
   return {row[0] for row in db.execute("SELECT filename FROM runner_capture_sources WHERE status NOT IN ('stored','spool_irrecoverable')")}

 def put_artifact(self,job,token,fence,entry,raw):
  manifest([entry])
  if type(raw)is not bytes or len(raw)!=entry['bytes']or hashlib.sha256(raw).hexdigest()!=entry['sha256']:raise DispatchError('runner_artifact_changed')
  with self.tx()as db:
   row=self._owned(db,job,token,fence)
   if row['state']!='started':raise DispatchError('runner_not_started')
   existing=db.execute('SELECT payload FROM artifacts WHERE job=? AND name=?',(job,entry['name'])).fetchone()
   if existing and json.loads(existing[0])!=entry:raise DispatchError('runner_artifact_registration_conflict')
   entries=[json.loads(r[0])for r in db.execute('SELECT payload FROM artifacts WHERE job=?',(job,))]
   if not existing:manifest(entries+[entry])
   folder=self.root/'artifacts'/job;folder.mkdir(parents=True,exist_ok=True);path=folder/entry['sha256']
   if folder.is_symlink()or path.is_symlink():raise DispatchError('runner_artifact_path_invalid')
   if path.exists():
    if path.read_bytes()!=raw:raise DispatchError('runner_artifact_changed')
   else:
    temp=folder/(entry['sha256']+'.'+secrets.token_hex(8)+'.tmp')
    with temp.open('xb')as handle:handle.write(raw);handle.flush();os.fsync(handle.fileno())
    os.replace(temp,path);fd=os.open(folder,os.O_RDONLY);os.fsync(fd);os.close(fd)
   db.execute('INSERT OR IGNORE INTO artifacts VALUES(?,?,?)',(job,entry['name'],canonical(entry).decode()))
 def _check_price_refresh_target(self, row, snapshot, outcome):
  """Bind scheduled counts or a canary receipt to the immutable dispatch input."""
  diagnostic = snapshot.get('network_diagnostic')
  if type(snapshot.get('canary')) is dict and 'network_diagnostic' in snapshot['canary']:
   raise DispatchError('runner_network_diagnostic_invalid')
  envelope = command(json.loads(row['input']))
  payload = envelope['payload']
  if has_refresh_progress(snapshot) and (
      row['actor']!=CATALOGUE_REFRESH_ACTOR or payload.get('scheduled') is not True
      or outcome not in {'done','error','cancelled'} or snapshot.get('status')!=outcome
      or snapshot.get('command')!=CATALOGUE_PRICE_REFRESH
      or snapshot.get('error_code')=='runner_price_refresh_work_budget' and (
          outcome!='error' or snapshot.get('partial') is not True)):
   raise DispatchError('runner_refresh_progress_unbound')
  if diagnostic is not None:
   from .browser_network_diagnostic import validate_diagnostic
   try:
    validate_diagnostic(diagnostic)
   except (ValueError, TypeError):
    raise DispatchError('runner_network_diagnostic_invalid') from None
   if envelope['kind'] == 'known_cards':
    self._check_known_card_diagnostic(row, snapshot, outcome, payload, diagnostic)
    return
   prior = json.loads(row['snapshot']) if row['snapshot'] else {}
   nomination = prior.get('canary')
   card = snapshot.get('canary')
   if (row['actor'] != CATALOGUE_REFRESH_ACTOR or payload.get('network_diagnostic') is not True
       or diagnostic['job_id'] != row['id'] or type(nomination) is not dict
       or type(card) is not dict or diagnostic['operation_id'] != nomination.get('operation_id')
       or card.get('operation_id') != nomination.get('operation_id')
       or nomination.get('target') != payload.get('target')
       or outcome not in {'done', 'error', 'cancelled'} or snapshot.get('status') != outcome
       or card.get('state') != 'settled' or card.get('admitted') is not True):
    raise DispatchError('runner_network_diagnostic_binding_invalid')
  elif 'network_diagnostic' in snapshot:
   raise DispatchError('runner_network_diagnostic_invalid')
  if row['actor'] != CATALOGUE_REFRESH_ACTOR:
   return
  target = payload.get('target')
  if target is None:
   return
  card = snapshot.get('canary')
  if (type(card) is not dict or card.get('target') != target
      or any(field in card and card[field] != expected for field, expected in target.items())
      or (card.get('admitted') is True and any(field not in card for field in target))):
   raise DispatchError('runner_price_refresh_target_receipt_mismatch')

 def _check_known_card_diagnostic(self, row, snapshot, outcome, payload, diagnostic):
  """Bind the closed ordinary-card summary to the terminal job and sealed target."""
  from .runner_protocol import known_card_diagnostic_operation

  if (payload.get('network_diagnostic') is not True or diagnostic['job_id'] != row['id']
      or row['source_seal'] != self.seal or row['cancel']
      or outcome != 'done' or snapshot.get('status') != 'done'
      or snapshot.get('known_cards_scope_complete') is not True
      or snapshot.get('business_complete') is not False
      or snapshot.get('report_unavailable') is not True):
   raise DispatchError('runner_network_diagnostic_binding_invalid')
  target, = payload['targets']
  rows = snapshot.get('rows')
  if type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict:
   raise DispatchError('runner_network_diagnostic_binding_invalid')
  result = rows[0].get('known_card_result')
  operation = known_card_diagnostic_operation(row['id'], target['url'])
  if (type(rows[0].get('index')) is not int or rows[0]['index'] != target['index']
      or type(result) is not dict or result.get('url') != target['url']
      or diagnostic['operation_id'] != operation
      or result.get('observation_id') not in (None, operation)):
   raise DispatchError('runner_network_diagnostic_binding_invalid')

 def complete(self,job,token,fence,entries,snapshot,outcome):
  """Publish under the live fence and bind scoped interrupted reports to their saved proof."""
  entries=manifest(entries);snap=public_snapshot(snapshot,job,entries)
  if outcome not in {'done','error','cancelled','uncertain'}:raise DispatchError('runner_outcome_invalid')
  with self.tx()as db:
   row=self._owned(db,job,token,fence)
   if row['state']!='started':raise DispatchError('runner_not_started')
   if json.loads(row['input']).get('kind') == SELECTED_CARD_PHOTO or snap.get('command') == SELECTED_CARD_PHOTO:
    self._selected_photo_receipt(row,snap,job,terminal=True)
    point=snap['rows'][0][SELECTED_CARD_PHOTO]
    required={
     'supplier-research-summary.xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
     'supplier-research-package.zip':'application/zip',
    }
    if point['reason_code']=='selected_card_observed':
     photo=f"selected-card-{point['operation_id']}.png"
     required[photo]='image/png'
     if not any(item['name']==photo and item['sha256']==point['observation']['image_sha256'] for item in entries):
      raise DispatchError('runner_selected_card_photo_artifact_invalid')
    if {entry['name']:entry['content_type'] for entry in entries}!=required:
     raise DispatchError('runner_selected_card_manifest_invalid')
   if json.loads(row['input']).get('kind')=='ordinary_card_reconciliation':
    from .ordinary_card_reconciliation import validate_result,KIND
    expected={'job_id','command','status','runner_snapshot','runner_snapshot_current_validation'}
    expected.add('result' if outcome=='done' else 'error_code')
    if set(snap)!=expected or snap.get('command')!=KIND or snap.get('status')!=outcome or entries:
     raise DispatchError('ordinary_card_completion_invalid')
    if outcome=='done':
     validate_result(snap.get('result'),json.loads(row['input'])['payload'])
    elif outcome!='cancelled' or snap.get('error_code')!='ordinary_card_cancelled' or 'result' in snap:
     raise DispatchError('ordinary_card_completion_invalid')
    if row['cancel'] and outcome=='done':
     # A cancellation after the worker heartbeat must not retain its read result.
     # Normalize under this same ownership/terminal transaction, not in a later view.
     outcome='cancelled'
     snap=dict(job_id=job,command=KIND,status='cancelled',error_code='ordinary_card_cancelled',
               runner_snapshot=True,runner_snapshot_current_validation=False)
   self._check_price_refresh_target(row, snap, outcome)
   if entries and snap.get('network_diagnostic') is not None and json.loads(row['input'])['kind']=='known_cards':
    raise DispatchError('runner_network_diagnostic_binding_invalid')
   catalogue_report=bool(entries) and snap.get('finalization_reason')==CATALOGUE_ADMISSION_REPORT
   supplier_report=bool(entries) and snap.get('finalization_reason')==SUPPLIER_HOLD_REPORT
   model_reason=model_stop_report_reason(snap) if entries else None
   checkpoint=json.loads(row['snapshot']) if entries and row['snapshot'] else {}
   # The stored stop still governs a manifest if the proposed terminal snapshot drops its markers.
   model_report=bool(entries) and (
    snap.get('finalization_reason')==MODEL_STOP_REPORT or model_reason is not None
    or checkpoint.get('finalization_reason')==MODEL_STOP_REPORT
    or model_stop_report_reason(checkpoint) is not None
   )
   if catalogue_report:
    if row['cancel']:raise DispatchError('runner_cancelled')
    stop=snap.get('catalogue_admission_stop')
    if (outcome!='error' or snap.get('partial') is not True or snap.get('business_complete') is not False
        or not catalogue_admission_stop_valid(stop,job)
        or checkpoint.get('finalization_reason')!=CATALOGUE_ADMISSION_REPORT
        or checkpoint.get('partial') is not True or checkpoint.get('business_complete') is not False
        or checkpoint.get('catalogue_admission_stop')!=snap['catalogue_admission_stop']):
     raise DispatchError('runner_catalogue_report_checkpoint_invalid')
   if supplier_report:
    if row['cancel']:raise DispatchError('runner_cancelled')
    if (outcome!='error' or not supplier_hold_report_valid(snap,job)
        or snap.get('partial') is not True or snap.get('business_complete') is not False
        or snap!=checkpoint
        or {entry['name'] for entry in entries}!={'supplier-research-summary.xlsx','supplier-research-package.zip'}):
     raise DispatchError('runner_supplier_report_checkpoint_invalid')
   if model_report:
    if row['cancel']:raise DispatchError('runner_cancelled')
    report_types={
      'supplier-research-summary.xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
      'supplier-research-package.zip':'application/zip',
    }
    if (outcome!='error' or command(json.loads(row['input']))['kind']!='research'
        or model_reason is None or snap.get('finalization_reason')!=MODEL_STOP_REPORT
        or snap.get('partial') is not True or snap.get('business_complete') is not False
        or snap!=checkpoint or {entry['name']:entry['content_type'] for entry in entries}!=report_types):
     raise DispatchError('runner_model_report_checkpoint_invalid')
   for entry in entries:
    registered=db.execute('SELECT payload FROM artifacts WHERE job=? AND name=?',(job,entry['name'])).fetchone()
    if not registered or json.loads(registered[0])!=entry:raise DispatchError('runner_artifact_unregistered')
    path=self.root/'artifacts'/job/entry['sha256']
    if path.is_symlink()or not path.is_file()or path.stat().st_size!=entry['bytes']or hashlib.sha256(path.read_bytes()).hexdigest()!=entry['sha256']:raise DispatchError('runner_artifact_missing')
   build = snap.get('command') == 'build' and json.loads(row['input']).get('kind') == 'build'
   if (catalogue_report or supplier_report or model_report or build) and self.clock()>=min(row['lease'],row['deadline']):
    raise DispatchError('runner_fence_lost')
   if row['cancel'] and (outcome=='done' or snap.get('error_code')=='runner_price_refresh_work_budget'):
    outcome='cancelled'
    if build:
     entries=[]
     snap.update(outputs=[],output_names={},log=[])
    if snap.get('error_code')=='runner_price_refresh_work_budget':
     snap.pop('error_code')
   if ORDINARY_CARD_CHECKPOINTS in snap:
    ordinary_card_checkpoints(snap,command(json.loads(row['input'])),fence,
                              previous=json.loads(row['snapshot']) if row['snapshot'] else None)
   if outcome in {'done','error','cancelled'}:
    snap['native_snapshot_status']=snap.get('status');snap['status']=outcome
   db.execute('UPDATE dispatch SET state=?,snapshot=?,manifest=?,outcome=? WHERE id=?',(outcome,canonical(snap).decode(),canonical(entries).decode(),outcome,job))
   return {'acknowledged':True,'state':outcome,'manifest_sha256':digest(entries)}
 def cancel(self,job):
  with self.tx()as db:
   if not db.execute('SELECT 1 FROM dispatch WHERE id=?',(job,)).fetchone():raise DispatchError('runner_job_missing')
   db.execute("UPDATE dispatch SET cancel=1,state=CASE WHEN state='queued' THEN 'cancelled' ELSE state END WHERE id=?",(job,))
  return self.public(job)
 def public(self,job):
  """Return the frozen execution snapshot and any separately authorized recovery reports."""
  identifier(job)
  with self.tx()as db:
   self._expire(db);row=db.execute('SELECT * FROM dispatch WHERE id=?',(job,)).fetchone()
   if not row:raise DispatchError('runner_job_missing')
   snap=json.loads(row['snapshot'])if row['snapshot']else {'job_id':job,'status':'pending','total':len(command(json.loads(row['input']))['payload'].get('positions',[])),'completed':0,'rows':[]}
   snap.update(dispatch_state=row['state'],cancel_requested=bool(row['cancel']),runner_snapshot=bool(row['snapshot']),runner_snapshot_current_validation=False)
   snap['downloads']=[dict(e,url=f'/runner-results/{job}/{e["sha256"]}')for e in json.loads(row['manifest']or'[]')]
   if row['state']in {'queued','claimed'}:snap['status']='pending'
   elif row['state']in {'done','error','cancelled'}:snap['status']=row['state']
   elif row['state']=='uncertain':snap.update(status='error',error_code='runner_execution_uncertain',error='Исполнение не подтверждено; автоматический повтор запрещён')
   snap.pop('recovered_report_status',None)
   recovery=db.execute('SELECT status FROM runner_lease_reports WHERE job=? AND fence=? AND sequence=?',
                       (job,row['fence'],row['sequence'])).fetchone()
   if recovery:
    ready=recovery['status']=='ready'
    snap.update(recovered_report_status=recovery['status'],partial=True,business_complete=False,
                report_unavailable=not ready)
   elif (row['state']=='uncertain' and row['outcome']=='runner_lease_lost'
         and row['source_seal']==self.seal and not row['cancel'] and row['snapshot']
         and not snap['downloads'] and command(json.loads(row['input']))['kind'] in {'research',SELECTED_CARD_PHOTO}):
    snap['recovered_report_status']='pending'
   return snap
 def artifact(self,job,sha):
  public=self.public(job);entry=next((e for e in public['downloads']if e['sha256']==sha),None)
  if not entry:raise DispatchError('runner_artifact_missing')
  path=self.root/'artifacts'/job/sha
  if path.is_symlink()or not path.is_file()or path.stat().st_size!=entry['bytes']or hashlib.sha256(path.read_bytes()).hexdigest()!=sha:raise DispatchError('runner_artifact_changed')
  return path,entry
 def record_drained_work(self, job, token, fence):
  """Record fenced drain proof for research or an admitted service price refresh.

  The latest saved result, terminal state and dispatch authority stay intact.
  An expired claim can record proof with its original token and fence. The
  proof only affects power eligibility and cannot renew a claim or run work.
  """
  identifier(job)
  with self.tx() as db:
   self._expire(db)
   row = db.execute('SELECT * FROM dispatch WHERE id=?', (job,)).fetchone()
   if (not row or row['state'] not in {'started', 'uncertain'}
       or not row['snapshot'] or row['source_seal'] != self.seal
       or type(fence) is not int or fence != row['fence']
       or type(token) is not str or not secrets.compare_digest(token, row['token'] or '')):
    raise DispatchError('runner_drained_proof_refused')
   kind = command(json.loads(row['input']))['kind']
   if kind == SELECTED_CARD_PHOTO:
    self._selected_photo_receipt(row,json.loads(row['snapshot']),job)
   elif kind != 'research':
    snapshot = json.loads(row['snapshot'])
    if (kind != CATALOGUE_PRICE_REFRESH or row['actor'] != CATALOGUE_REFRESH_ACTOR
        or type(snapshot) is not dict or snapshot.get('job_id') != job or snapshot.get('command') != kind
        or snapshot.get('status') != 'running' or snapshot.get('price_refresh_checkpoint') is not True):
     raise DispatchError('runner_drained_proof_refused')
   db.execute('INSERT OR REPLACE INTO runner_drained_work VALUES (?, ?)', (job, fence))
   return {'recorded': True}

 def _power_blockers(self, db):
  """Share claim and power admission for active work and unrecovered uncertainty.

  A ready ordinary report records that the exact drained execution was recovered
  after STOPPED. Keep its uncertainty and fence in history without blocking
  independent work. The sealed read-only reconciliation command can also stop
  after lease expiry: it has no external/capture/catalogue writes and remains
  uncertain without replay. All other missing drain evidence still blocks.
  """
  return db.execute("""
   SELECT COUNT(*),
          COUNT(CASE WHEN d.state IN ('claimed','started') OR proof.job IS NULL THEN 1 END)
   FROM dispatch AS d
   LEFT JOIN runner_drained_work AS proof ON proof.job=d.id AND proof.fence=d.fence
   WHERE d.state IN ('claimed','started','uncertain')
     AND NOT EXISTS (SELECT 1 WHERE d.state='uncertain' AND d.source_seal=? AND d.lease<=?
              AND json_extract(d.input,'$.kind')='ordinary_card_reconciliation')
     AND NOT EXISTS (
         SELECT 1 FROM runner_lease_reports AS recovered
         WHERE d.state='uncertain' AND d.outcome='runner_lease_lost'
           AND d.source_seal=?
           AND (json_extract(d.input,'$.kind')='research'
                OR (json_type(d.input,'$.version') IS NULL
                    AND json_type(d.input,'$.positions')='array'
                    AND json_extract(d.input,'$.acquisition_mode') IN ('catalogue_read','missing_data')))
           AND proof.job IS NOT NULL AND d.manifest IS NOT NULL AND d.manifest!='[]'
           AND recovered.job=d.id AND recovered.fence=d.fence
           AND recovered.sequence=d.sequence AND recovered.status='ready'
     )
  """, (self.seal,self.clock(),self.seal)).fetchone()

 def power_demand(self):
  """Read power demand and shutdown eligibility in the lease-expiry transaction."""
  with self.tx()as db:
   self._expire(db);r=db.execute('SELECT * FROM lifecycle').fetchone()
   queued=db.execute("SELECT count(*) FROM dispatch WHERE state='queued'").fetchone()[0]
   blockers,stop_blockers=self._power_blockers(db)
   return {'queued':queued,'blockers':blockers,'stop_blockers':stop_blockers,'lifecycle':dict(phase=r['phase'],vm_id=r['vm'],action=r['action'],request_id=r['request'],generation=r['generation'],intent=r['intent'])}
 def store_input(self,entry,raw):
  # Content address is independent of filename/index; immutable bytes precede enqueue.
  if type(raw)is not bytes or len(raw)!=entry['bytes']or hashlib.sha256(raw).hexdigest()!=entry['sha256']:raise DispatchError('runner_input_changed')
  folder=self.root/'inputs';folder.mkdir(exist_ok=True);path=folder/entry['sha256']
  if folder.is_symlink()or path.is_symlink():raise DispatchError('runner_input_path_invalid')
  if path.exists():
   if path.read_bytes()!=raw:raise DispatchError('runner_input_changed')
  else:
   temp=folder/(entry['sha256']+'.'+secrets.token_hex(8)+'.tmp')
   with temp.open('xb')as h:h.write(raw);h.flush();os.fsync(h.fileno())
   os.replace(temp,path);fd=os.open(folder,os.O_RDONLY);os.fsync(fd);os.close(fd)
 def input_file(self,job,sha,token=None,fence=None,actor=None):
  with self.tx()as db:
   if token is not None:r=self._owned(db,job,token,fence)
   else:
    r=db.execute('SELECT * FROM dispatch WHERE id=?',(identifier(job),)).fetchone()
    if not r or actor!=r['actor']:raise DispatchError('runner_input_actor_invalid')
   q=command(json.loads(r['input']))
   entries=q['payload'].get('sources',[])if q['kind']=='parse'else[]
   entry=next((x for x in entries if x['sha256']==sha),None)
   if not entry:raise DispatchError('runner_input_unregistered')
   path=self.root/'inputs'/sha
   if path.is_symlink()or not path.is_file()or path.stat().st_size!=entry['bytes']or hashlib.sha256(path.read_bytes()).hexdigest()!=sha:raise DispatchError('runner_input_changed')
   return path,entry
 @contextmanager
 def lifecycle_fence(self,vm_id,action,request_id):
  """Reserve one power transition and recheck idle state atomically on stop."""
  if action not in {'start','stop'}or not all(type(v)is str and re.fullmatch('[A-Za-z0-9_-]{1,128}',v)for v in (vm_id,request_id)):raise DispatchError('runner_lifecycle_invalid')
  with self.tx()as db:
   self._expire(db);old=db.execute('SELECT * FROM lifecycle').fetchone()
   if old['action']==action and old['request']==request_id and old['vm']==vm_id:generation=old['generation']
   else:
    if old['phase']in {'STARTING','STOPPING'}:raise DispatchError('runner_lifecycle_pending')
    if action == 'stop':
     queued = db.execute("SELECT 1 FROM dispatch WHERE state='queued'").fetchone()
     blockers, stop_blockers = self._power_blockers(db)
     # Queued jobs behind terminal uncertainty cannot be claimed or wake
     # the VM. Runnable jobs still win an idle-to-stop race.
     if stop_blockers or (queued and not blockers):
      raise DispatchError('runner_not_idle')
    generation=old['generation']+1
    db.execute('UPDATE lifecycle SET vm=?,phase=?,action=?,request=?,generation=?,intent=?',(vm_id,'STARTING'if action=='start'else'STOPPING',action,request_id,generation,''))
  yield LifecycleGrant(self,vm_id,action,request_id,generation)
 def reconcile_lifecycle(self,grant,state):
  state=getattr(state,'value',state)
  if type(state)is str:state=state.upper()
  target='RUNNING'if grant.action=='start'else'STOPPED'
  if state!=target:raise DispatchError('runner_lifecycle_unconfirmed')
  with self.tx()as db:
   row=db.execute('SELECT * FROM lifecycle').fetchone()
   if (row['vm'],row['action'],row['request'],row['generation'])==(grant.vm_id,grant.action,grant.request_id,grant.generation)and row['phase']==target and row['intent']:return
   grant._check(db,require_intent=True);db.execute('UPDATE lifecycle SET phase=?',(target,))

class LifecycleGrant:
 def __init__(self,store,vm_id,action,request_id,generation):self.store=store;self.vm_id=vm_id;self.action=action;self.request_id=request_id;self.generation=generation
 def _check(self,db,require_intent=False):
  row=db.execute('SELECT * FROM lifecycle').fetchone()
  if (row['vm'],row['action'],row['request'],row['generation'])!=(self.vm_id,self.action,self.request_id,self.generation)or row['phase']not in ({'STARTING','RUNNING'}if self.action=='start'else{'STOPPING','STOPPED'})or require_intent and not row['intent']:raise DispatchError('runner_lifecycle_fence_lost')
  return row
 def publish_intent(self,intent_id):
  if type(intent_id)is not str or not re.fullmatch('[A-Za-z0-9_-]{1,128}',intent_id):raise DispatchError('runner_lifecycle_intent_invalid')
  with self.store.tx()as db:
   row=self._check(db)
   if row['intent']and row['intent']!=intent_id:raise DispatchError('runner_lifecycle_intent_conflict')
   db.execute('UPDATE lifecycle SET intent=?',(intent_id,))
 def assert_current(self):
  with self.store.tx()as db:self._check(db)
