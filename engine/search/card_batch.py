"""Immutable captured facts and bounded job-owned text extraction batches."""
from __future__ import annotations
from contextvars import ContextVar
from contextlib import contextmanager
from concurrent.futures import Future
from dataclasses import dataclass
from collections import deque
import hashlib,json,threading,time,uuid
import sys
from .failure_policy import ResearchControlError
from ..llm import LLMUnavailable, ModelOutputInvalid

class CardBatchInputLimit(ModelOutputInvalid):
 def __init__(self):super().__init__('invalid_schema')
 def diagnostic(self):
  return {**super().diagnostic(),'code':'extract_failed','reason':'Данные карточки превышают ограничение пакета; извлечение не запускалось','batch_input_rejected':True}


class RecordedCardModelUnavailable(LLMUnavailable):
    """The recorded-price execution cannot provide the required strict model route."""

    def __init__(self):
        """Mark refusal before sending model input, without leaking any configuration detail."""
        super().__init__('Строгая модель недоступна для обновления сохранённой карточки')


_KNOWN_FIELDS={'product_title','matches_requested_product','match_reason','price_unit','listed_price_with_vat','price_with_vat','package_quantity','listed_price_covers_multiple_requested_units','seller_inn','region_status','region_evidence','city','moscow_pickup'}
_REGION_FIELDS = frozenset({'region_status', 'region_evidence', 'city', 'moscow_pickup', 'in_moscow_region'})
_CONVERSION_FIELDS = frozenset({'price_with_vat', 'package_quantity', 'listed_price_covers_multiple_requested_units'})
_LEGACY_BATCH_REPLY = ('\nReturn {"cards":[{"id":"exact request id","extraction":{...}}]}. One independent '
                       'extraction per request. Never mix cards. Preserve exact IDs. Return ONLY unresolved_fields; '
                       'readonly_observed_fields cannot be changed. Use null prices when uncertain.')
_BATCH_REPLY = ('\nВерни JSON {"cards":[{"id":"точный входной id","extraction":{...}}]}. '
                'Обработай карточки независимо, сохрани точные id. Возвращай только ключи из '
                'unresolved_fields каждой карточки. Не меняй readonly_observed_fields.')
_SOURCE_ONLY_FIELDS = (
    'Извлеки буквальные сведения основной карточки. listed_price_with_vat — числовая сумма, '
    'как она напечатана, без предположений о НДС, либо null. Цена «от», диапазон, цена по '
    'запросу и стоимость доставки не являются текущей ценой товара. price_unit — буквальная '
    'единица продажи, если она указана. product_title — название товара; matches_requested_product '
    '— соответствие запрошенной модели и назначению; match_reason — краткое обоснование; '
    'seller_inn — ИНН продавца, если прямо указан. '
)
_SOURCE_ONLY_SYSTEM = (_SOURCE_ONLY_FIELDS + 'Пропускай неизвестные строковые и логические поля, '
                       'не заполняй их null. Не угадывай отсутствующие сведения.')
_GIGA_CARD_SYSTEM = (_SOURCE_ONLY_FIELDS + _BATCH_REPLY +
                     ' Вложи поля только в объект extraction. Включи все его обязательные ключи из схемы. '
                     'Если значение неизвестно, верни null. Сумма должна быть JSON-числом без кавычек.')
_GIGA_FIELD_TYPES = {'product_title':'string', 'matches_requested_product':'boolean',
                     'match_reason':'string', 'price_unit':'string', 'listed_price_with_vat':'number',
                     'seller_inn':'string'}


class SourceOnlyCardFields(dict):
    """Validated extraction marked by the local server-approved request policy."""


def _prepare_native_model_cards(requests, legacy_system):
    """Set per-card instructions once from server approval, without splitting model batches."""
    from .catalogue_producer import _NATIVE_SOURCE_PRICE

    default_system = legacy_system + _LEGACY_BATCH_REPLY
    if not _NATIVE_SOURCE_PRICE.get():
        return default_system, frozenset()
    from ..llm import captured_request_guard
    from ..region_policy import region_approval

    guard = captured_request_guard()
    if guard is not None and guard.run_limits is not None:
        return default_system, frozenset()
    approved = frozenset(card['id'] for card in requests if region_approval({'url': card['url']}))
    if not approved:
        return default_system, approved
    for card in requests:
        if card['id'] in approved:
            card['readonly_observed_fields'] = {
                key: value for key, value in card['readonly_observed_fields'].items() if key not in _REGION_FIELDS
            }
            card['unresolved_fields'] = [key for key in card['unresolved_fields']
                                         if key not in _REGION_FIELDS | _CONVERSION_FIELDS]
            card['price_policy'] = 'source_only'
    if len(approved) == len(requests):
        return _SOURCE_ONLY_SYSTEM + _BATCH_REPLY, approved
    system = ('Обрабатывай правила отдельно для каждого id. Для карточек с price_policy=source_only '
              'применяй только первый раздел. Второй раздел применяй только к остальным карточкам.\n'
              'Первый раздел. ' + _SOURCE_ONLY_SYSTEM + '\nВторой раздел. ' + legacy_system)
    return system + _BATCH_REPLY, approved


def _strict_giga_schema(requests, approved):
    """Close the response shape only for one already approved, uncapped executor card."""
    if len(requests) != 1 or requests[0]['id'] not in approved:
        return None
    from ..cloudru import gigachat_card_configured
    from ..llm import captured_request_guard

    guard = captured_request_guard()
    if guard is None or guard.run_limits is not None or not gigachat_card_configured():
        return None
    request, = requests
    fields = request['unresolved_fields']
    if not set(fields) <= _GIGA_FIELD_TYPES.keys():
        raise CardBatchSchemaInvalid('extraction')
    extraction = {'type':'object', 'properties':{name:{'type':[_GIGA_FIELD_TYPES[name], 'null']} for name in fields},
                  'required':fields, 'additionalProperties':False}
    item = {'type':'object', 'properties':{'id':{'type':'string', 'enum':[request['id']]}, 'extraction':extraction},
            'required':['id','extraction'], 'additionalProperties':False}
    return {'type':'object', 'properties':{'cards':{'type':'array', 'items':item}},
            'required':['cards'], 'additionalProperties':False}


def _refuse_recorded_model(requests, approved):
    """Distinguish a local approval refusal from unavailable strict execution authority."""
    from ..llm import captured_request_guard
    from .catalogue import RecordedRefreshRefused

    guard = captured_request_guard()
    if (len(requests) == 1 and guard is not None and guard.run_limits is None
            and requests[0]['id'] not in approved):
        raise RecordedRefreshRefused('refresh_card_model_not_applicable')
    raise RecordedCardModelUnavailable()


def _strict_giga_fields(supplied, request):
    """Enforce per-card keys and omit only explicit unknowns before native typed validation."""
    if set(supplied) != set(request['unresolved_fields']):
        raise CardBatchSchemaInvalid('extraction')
    amount = supplied.get('listed_price_with_vat')
    if type(amount) is int and abs(amount) > sys.float_info.max:
        raise CardBatchSchemaInvalid('field_type', field='listed_price_with_vat',
                                     received='number', expected='finite_number')
    return {name:value for name,value in supplied.items() if value is not None}


def json_type(value):
 return {type(None):'null',bool:'boolean',int:'number',float:'number',str:'string',list:'array',dict:'object'}.get(type(value),'other')
class CardBatchSchemaInvalid(ModelOutputInvalid):
 def __init__(self,stage,*,field=None,received=None,expected=None,count=None):
  if stage not in {'wrapper','cards','item','id','duplicate_id','missing_id','extraction','field_type','readonly_mismatch','merged_fields'}:raise ValueError('Unknown batch stage')
  self.details={'batch_schema_stage':stage}
  if field in _KNOWN_FIELDS:self.details['batch_schema_field']=field
  if received in {'null','boolean','number','string','array','object','other'}:self.details['batch_received_type']=received
  if expected in {'null','boolean','number','string','array','object','known_id','valid_enum','finite_number'}:self.details['batch_expected_type']=expected
  if type(count) is int:self.details['batch_item_count']=max(0,min(10000,count))
  super().__init__('invalid_schema')
 def diagnostic(self):return {**super().diagnostic(),**self.details}

@dataclass(frozen=True)
class CardSnapshot:
 card_id: str
 payload: str
 sha256: str
 deadline: float | None
 @classmethod
 def create(cls,facts,deadline=None):
  if facts.get('url') and facts.get('captured_at'):
   from .whitelist import capture_seller_reference
   facts={**facts,'seller_reference_snapshot':capture_seller_reference(facts['url'],facts['captured_at'])}
  payload=json.dumps(facts,ensure_ascii=False,sort_keys=True,allow_nan=False)
  return cls(uuid.uuid4().hex,payload,hashlib.sha256(payload.encode()).hexdigest(),deadline)
 def facts(self):return json.loads(self.payload)

 def retain(self,root):
  """Durable captured input, not a quotation proof or qualification receipt."""
  from pathlib import Path
  import math,re
  from .session import bounded_timeout
  bounded_timeout(1)
  if type(self.card_id) is not str or not re.fullmatch('[a-f0-9]{32}',self.card_id):raise ValueError('Invalid captured input identifier')
  facts=self.facts()
  if len(self.payload.encode())>1024*1024:raise CardBatchInputLimit()
  record={'version':1,'id':self.card_id,'payload':self.payload,'sha256':self.sha256,'deadline':self.deadline if self.deadline is None or math.isfinite(self.deadline) else None,'deadline_unbounded':self.deadline is not None and not math.isfinite(self.deadline)}
  raw=json.dumps(record,ensure_ascii=False,allow_nan=False).encode()
  root=Path(root).resolve();folder=root/'captured_inputs';folder.mkdir(parents=True,exist_ok=True);path=folder/(self.card_id+'.json')
  if folder.resolve().parent!=root or path.resolve().parent!=folder.resolve():raise ValueError('Captured input path is not owned')
  if path.exists():
   if path.stat().st_size>3*1024*1024:raise ValueError('Captured input size exceeded')
   if path.read_bytes()!=raw:raise ValueError('Captured input changed')
  else:
   with path.open('xb') as file:file.write(raw)
  return {'ref':str(path.relative_to(root)),'record_sha256':hashlib.sha256(raw).hexdigest(),'snapshot_sha256':self.sha256,'card_id':self.card_id,'url':facts.get('url'),'captured_at':facts.get('captured_at')}

class CardCapturePending(ResearchControlError):
 def __init__(self,snapshot):self.snapshot=snapshot;super().__init__('Captured card awaits bounded text extraction')

@dataclass
class PendingCards:
 future: Future
 resume: object

_COORDINATOR=ContextVar('card_batch_coordinator',default=None)
_REPLAY=ContextVar('card_batch_replay',default=None)
@contextmanager
def card_batch_scope(coordinator=None,replay=None):
 a=_COORDINATOR.set(coordinator);b=_REPLAY.set(replay)
 try:yield
 finally:_REPLAY.reset(b);_COORDINATOR.reset(a)
def replay_for(url):return (_REPLAY.get() or {}).get(url)
def pending_enabled():return _COORDINATOR.get() is not None
def replay_started_at():
 values=_REPLAY.get() or {}
 return min((value[0].facts()['captured_at'] for value in values.values()),default=None)

def extraction_request(snapshot):
 f=snapshot.facts()
 from .agent import _literal_card_fields
 from ..source_quote import primary_text
 fields=_literal_card_fields(snapshot)
 all_fields=('product_title','matches_requested_product','match_reason','price_unit','listed_price_with_vat','price_with_vat','package_quantity','listed_price_covers_multiple_requested_units','seller_inn','region_status','region_evidence','city','moscow_pickup')
 text=primary_text(f['text'])
 # Main-card excerpt plus currency/denomination/conditions; omit unrelated footer.
 import re
 lines=text.splitlines();indexes=set(range(min(len(lines),30)))
 for i,line in enumerate(lines):
  if re.search(r'₽|руб|RUB|за\s+|ИНН|только\s+для|при\s+(?:заказ|покупк)|по\s+карте',line,re.I):indexes.update(range(max(0,i-2),min(len(lines),i+3)))
 excerpt='\n'.join(lines[i] for i in sorted(indexes))[:6000]
 return {'id':snapshot.card_id,'snapshot_sha256':snapshot.sha256,'url':f['url'],
         'captured_at':f['captured_at'],'requested_name':f['expected_name'],
         'requested_type_mark':f['expected_type_mark'],'requested_unit':f['expected_unit'],
         'readonly_observed_fields':fields,'unresolved_fields':[k for k in all_fields if k not in fields],'main_card_excerpt':excerpt,'excerpt_truncated':len(excerpt)<len(text)}

def batch_payload(snapshots):
 requests=[extraction_request(s) for s in snapshots]
 return requests,json.dumps({'cards':requests},ensure_ascii=False)

def extract_batch(snapshots):
 """Use exact card IDs and require the approved strict route for recorded refresh."""
 from ..llm import complete_json,ModelOutputInvalid,MODEL_OPERATION_TIMEOUT_SECONDS
 from .catalogue_producer import _NATIVE_SOURCE_PRICE
 from .agent import EXTRACT_SYSTEM,_validate_extraction_fields
 requests=[extraction_request(snapshot) for snapshot in snapshots]
 system,approved=_prepare_native_model_cards(requests,EXTRACT_SYSTEM)
 payload=json.dumps({'cards':requests},ensure_ascii=False)
 if len(payload)>60000:raise CardBatchInputLimit()
 strict_schema=_strict_giga_schema(requests,approved)
 if strict_schema is None and _NATIVE_SOURCE_PRICE.get() == 'recorded':
  _refuse_recorded_model(requests,approved)
 options={}
 if strict_schema is not None:
  system=_GIGA_CARD_SYSTEM
  options=dict(response_schema=strict_schema,cloudru_gigachat_card=True)
 value=complete_json(payload,system=system,timeout_seconds=MODEL_OPERATION_TIMEOUT_SECONDS,max_tokens=4096,**options)
 from ..cloudru_failover import ModelDict
 # Trusted provider metadata is an attribute, never a JSON/source field.
 # Normalize only this exact outer wrapper; all nested checks stay strict.
 if type(value) is ModelDict:value=dict(value)
 if type(value) is not dict:raise CardBatchSchemaInvalid('wrapper',received=json_type(value),expected='object')
 if strict_schema is not None and set(value)!={'cards'}:raise CardBatchSchemaInvalid('wrapper')
 if type(value.get('cards')) is not list:raise CardBatchSchemaInvalid('cards',received=json_type(value.get('cards')),expected='array')
 expected={s.card_id for s in snapshots};mapped={};duplicates=set()
 for item in value['cards']:
  if type(item) is not dict:raise CardBatchSchemaInvalid('item',received=json_type(item),expected='object',count=len(value['cards']))
  if strict_schema is not None and set(item)!={'id','extraction'}:raise CardBatchSchemaInvalid('item')
  if type(item.get('id')) is not str:raise CardBatchSchemaInvalid('id',received=json_type(item.get('id')),expected='string')
  if item['id'] not in expected:raise CardBatchSchemaInvalid('id',received='string',expected='known_id')
  if item['id'] in mapped:duplicates.add(item['id'])
  mapped[item['id']]=item.get('extraction')
 result={}
 for snapshot in snapshots:
  try:
   if snapshot.card_id in duplicates:raise CardBatchSchemaInvalid('duplicate_id',count=len(value['cards']))
   if snapshot.card_id not in mapped:raise CardBatchSchemaInvalid('missing_id',count=len(value['cards']))
   request=next(r for r in requests if r['id']==snapshot.card_id)
   if type(mapped[snapshot.card_id]) is not dict:raise CardBatchSchemaInvalid('extraction',received=json_type(mapped[snapshot.card_id]),expected='object')
   supplied=mapped[snapshot.card_id]
   if strict_schema is not None:
    supplied=_strict_giga_fields(supplied,request)
   elif snapshot.card_id in approved:
    supplied={key:value for key,value in supplied.items() if key not in _REGION_FIELDS | _CONVERSION_FIELDS}
   supplied=_validate_extraction_fields(supplied)
   readonly=request['readonly_observed_fields']
   mismatch=next((k for k,v in supplied.items() if k not in request['unresolved_fields'] and (k not in readonly or v!=readonly[k])),None)
   if mismatch is not None:raise CardBatchSchemaInvalid('readonly_mismatch',field=mismatch,received=json_type(supplied[mismatch]))
   try:data=_validate_extraction_fields(dict(readonly,**supplied))
   except CardBatchSchemaInvalid as error:
    error.details['batch_schema_stage']='merged_fields';raise
   if snapshot.card_id in approved:data=SourceOnlyCardFields(data)
   result[snapshot.card_id]=(data,None)
  except ModelOutputInvalid as error:result[snapshot.card_id]=(None,error)
 return result

class CardBatchCoordinator:
 """One model worker; capture workers enqueue without waiting for the model."""
 def __init__(self,guard,cancelled=lambda:False,extractor=extract_batch,policy=None):
  self.policy=policy
  self.guard=guard;self.cancelled=cancelled;self.extractor=extractor
  self.condition=threading.Condition();self.queue=deque();self.closed=False;self.producers=1
  self.thread=threading.Thread(target=self._run,name='card-text-batches',daemon=True);self.thread.start()
 def submit(self,snapshot,on_metric=None):
  future=Future();future.metric_sink=on_metric
  try:
   if len(batch_payload([snapshot])[1])>60000:raise CardBatchInputLimit()
  except Exception as error:
   future.set_result((snapshot,None,error));return future
  with self.condition:
   if self.closed or len(self.queue)>=64:
    from ..llm import ModelOutputInvalid
    future.set_result((snapshot,None,ModelOutputInvalid('invalid_schema')))
   else:self.queue.append((snapshot,future,time.monotonic()));self.condition.notify_all()
  return future
 def producer_activity(self,active,waiting):
  with self.condition:self.producers=active+waiting;self.condition.notify_all()
 def flush(self):
  with self.condition:
   for i,(s,f,t) in enumerate(self.queue):self.queue[i]=(s,f,0)
   self.condition.notify_all()
 def close(self):
  with self.condition:self.closed=True;self.condition.notify_all()
  self.thread.join()  # Calls retain their original finite session/model deadlines.
 def _run(self):
  from .session import research_session,bounded_timeout,SearchBudgetExceeded
  while True:
   with self.condition:
    while not self.queue and not self.closed:self.condition.wait(.05)
    if not self.queue:return
    oldest=self.queue[0][0]
    remaining=oldest.deadline-time.monotonic() if oldest.deadline is not None else 5
    if len(self.queue)<5 and not self.closed and self.producers and time.monotonic()-self.queue[0][2]<5 and remaining>0 and not self.cancelled() and not self.guard.diagnostic():
     self.condition.wait(min(.05,remaining));continue
    batch=[];size=0
    while self.queue and len(batch)<10:
     snapshot,future,stamp=self.queue[0]
     try:length=len(batch_payload([*(s for s,f in batch),snapshot])[1])
     except Exception as error:
      self.queue.popleft();future.set_result((snapshot,None,error));continue
     if length>60000:
      if batch:break
      self.queue.popleft();future.set_result((snapshot,None,CardBatchInputLimit()));continue
     self.queue.popleft();batch.append((snapshot,future));size=length
   valid=[]
   for s,f in batch:
    try:
     with research_session(llm_guard=self.guard,cancelled=self.cancelled,deadline=s.deadline):bounded_timeout(1)
     valid.append((s,f))
    except ResearchControlError as error:f.set_result((s,None,error))
   if not valid:continue
   deadlines=[s.deadline for s,f in valid if s.deadline is not None]
   deadline=min(deadlines) if deadlines else None
   try:
    with research_session(llm_guard=self.guard,cancelled=self.cancelled,deadline=deadline):
     bounded_timeout(1)
     from ..telemetry import stream_metrics,capture_metrics,timed_stage,record_stage
     sink=valid[0][1].metric_sink
     if sink is not None and self.policy is not None:
      with stream_metrics(sink,self.policy),capture_metrics(),timed_stage('card_batch',f'cards={len(valid)}'):
       values=self.extractor([s for s,f in valid])
     else:values=self.extractor([s for s,f in valid])
     bounded_timeout(1)
    for s,f in valid:
     try:
      with research_session(llm_guard=self.guard,cancelled=self.cancelled,deadline=s.deadline):bounded_timeout(1)
      data,error=values[s.card_id];f.set_result((s,data,error))
     except ResearchControlError as error:f.set_result((s,None,error))
   except Exception as error:
    for s,f in valid:f.set_result((s,None,error))
