"""Durable neutral source observations. Reading known entries never starts acquisition.

This store is provenance, not financial approval. Projection must apply the normal
identity, price-role, unit/quantity, seller and region rules to current observations.
"""
from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, asdict
from enum import Enum
import hashlib,json,math,re,sqlite3,time,uuid
from pathlib import Path
from urllib.parse import urlsplit,urlunsplit
from typing import Callable, Iterable, Iterator

from .committed_acquisition import acknowledged_append

VERSION=1
class _PrimarySourceAbsent(Enum):
 VALUE='absent'

def validate_primary_source(value):
 if type(value)is dict and value.get('role')=='http_primary_dom':
  if set(value)!={'role','ref','record_sha256','body_sha256','observed_at'}or not re.fullmatch(r'http_cards/[a-f0-9]{32}\.json',value.get('ref','')):raise ValueError('Invalid HTTP primary source')
  _digest(value['record_sha256']);_digest(value['body_sha256']);_stamp(value['observed_at']);return value
 if type(value)is not dict or set(value)!={'role','ref','record_sha256','body_sha256','main_facts'} or value.get('role')!='rendered_primary_dom':raise ValueError('Invalid primary source')
 if type(value['ref'])is not str or not re.fullmatch(r'rendered_cards/[a-f0-9]{32}\.json',value['ref']):raise ValueError('Invalid primary source path')
 _digest(value['record_sha256']);_digest(value['body_sha256'])
 frame=value['main_facts']
 if type(frame)is not dict or set(frame)!={'ref','sha256','observed_at'} or type(frame['ref'])is not str or not re.fullmatch(r'main_facts/[a-f0-9]{32}\.json',frame['ref']):raise ValueError('Invalid primary frame')
 _digest(frame['sha256']);_stamp(frame['observed_at'])
 return value
class CatalogueStoreError(RuntimeError):pass
class CatalogueConflict(CatalogueStoreError):pass

def _json(value):
 try:return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
 except (ValueError,TypeError) as error:raise ValueError('Invalid catalogue data') from error

def _text(value,limit=4096,empty=False):
 if type(value) is not str or len(value)>limit or (not empty and not value.strip()):raise ValueError('Invalid text')
 return value

def _stamp(value):
 if type(value) not in (float,int) or not math.isfinite(value) or not 0<value<=time.time():raise ValueError('Invalid observation date')
 return value

def _amount(value,*,optional=False):
 if optional and value is None:return
 if type(value) not in (float,int) or not math.isfinite(value) or value<=0:raise ValueError('Invalid raw amount')

def _url(value):
 _text(value)
 try:u=urlsplit(value);host=u.hostname;port=u.port
 except ValueError as error:raise ValueError('Invalid source URL') from error
 if u.scheme not in {'http','https'} or not host or u.username or u.password:raise ValueError('Invalid source URL')
 return urlunsplit((u.scheme,host.lower()+(':'+str(port) if port else ''),u.path or '/',u.query,''))

def safe_diagnostics(values):
 """Known server diagnostic fields only; no SDK objects, bodies or header data."""
 result=[]
 for value in (values if type(values) in (list,tuple) else ())[:32]:
  if type(value) is not dict:continue
  item={}
  for field in ('code','failure_source','failure_scope','failure_cause','capture_stage','capture_error_type','transport_error_code'):
   text=value.get(field)
   if type(text) is str and re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,79}',text):item[field]=text
  for field in ('automatic_replay','after_send_uncertain'):
   if type(value.get(field)) is bool:item[field]=value[field]
  reason=value.get('reason')
  if type(reason) is str:item['reason']=reason[:2048]
  if type(value.get('http_status')) is int and 100<=value['http_status']<=599:item['http_status']=value['http_status']
  stamp=value.get('observed_at')
  if type(stamp) in (float,int) and math.isfinite(stamp) and 0<stamp<=time.time():item['observed_at']=stamp
  observation=value.get('observation_id')
  if item.get('code') in {'price_on_request','model_output_invalid','price_or_unit_unconfirmed','conditional_base_price'} and type(observation) is str and re.fullmatch(r'[a-f0-9]{32}',observation):
   item['observation_id']=observation
  for field in ('url','failure_host'):
   try:
    if value.get(field):item[field]=_url(value[field]) if field=='url' else _host(value[field])
   except ValueError:pass
  if item:result.append(item)
 return result

def safe_deferred_check(value,host):
 """Typed unattempted supplier admission, separate from product observation."""
 fields=set('host status reason reason_code health_state failure_code checked_at deferred_at retry_at product_presence queries cards errors reused'.split())
 if type(value) is not dict or set(value)!=fields or value['host']!=host:raise ValueError('Invalid supplier deferral')
 _host(host)
 if value['status']!='incomplete' or value['product_presence']!='unknown':raise ValueError('Invalid supplier deferral')
 if value['reason_code'] not in {'supplier_cooldown','supplier_probe_in_progress'} or value['health_state'] not in {'unknown','healthy','cooldown','half_open'}:raise ValueError('Invalid supplier deferral')
 from .supplier_health_store import SUPPLIER_FAILURES
 if value['failure_code'] is not None and value['failure_code'] not in {v.value for v in SUPPLIER_FAILURES}:raise ValueError('Invalid supplier deferral')
 expected='Supplier check deferred: '+value['reason_code']+('; observed '+value['failure_code'] if value['failure_code'] else '')
 if value['reason']!=expected:raise ValueError('Invalid supplier deferral')
 if any(type(value[k]) is not int or value[k]!=0 for k in ('queries','cards','errors')) or type(value['reused']) is not bool:raise ValueError('Invalid supplier deferral')
 _stamp(value['deferred_at'])
 if value['checked_at'] is not None:_stamp(value['checked_at'])
 if value['reused']!=(value['checked_at'] is not None) or (value['checked_at'] is not None and value['checked_at']>value['deferred_at']):raise ValueError('Invalid supplier deferral')
 stamp=value['retry_at']
 if stamp is not None and (type(stamp) not in (int,float) or not math.isfinite(stamp) or stamp<value['deferred_at']):raise ValueError('Invalid supplier deferral')
 return json.loads(_json(value))

def supplier_defer_reason(check):
 labels={'network_timeout':'поставщик не ответил в срок','network_error':'ошибка соединения с поставщиком','http_rate_limited':'поставщик ограничил частоту запросов','http_unavailable':'сайт поставщика временно недоступен','http_forbidden':'сайт отказал в доступе','captcha':'сайт требует CAPTCHA','bot_protection':'сайт использует защиту от ботов'}
 reason='Карточка пока проверяется другим процессом' if check['reason_code']=='supplier_probe_in_progress' else 'Проверка поставщика отложена: '+labels.get(check['failure_code'],'временная недоступность сайта')
 return reason


def selected_photo_deferral(value, host, attempted_at):
    """Validate a no-send receipt without assigning any card-operation state."""
    if (type(value) is not dict or set(value) != {'job_id', 'operation_id', 'stage', 'request_sent', 'check'}
            or type(value['job_id']) is not str or re.fullmatch('[a-f0-9]{12}', value['job_id']) is None
            or type(value['operation_id']) is not str or re.fullmatch('[a-f0-9]{32}', value['operation_id']) is None
            or value['stage'] != 'supplier_admission' or value['request_sent'] is not False):
        raise ValueError('Invalid selected photo deferral')
    check = safe_deferred_check(value['check'], host)
    if check['deferred_at'] > attempted_at:
        raise ValueError('Selected photo deferral postdates journal event')
    return {**value, 'check': check}


def selected_photo_deferral_reason(receipt):
    """Render validated admission evidence for existing journal and matrix columns."""
    from datetime import UTC, datetime

    check = receipt['check']
    reason = (
        f"selected_proof_failed: {supplier_defer_reason(check)}. "
        f"Допуск поставщика ({check['reason_code']}); запрос не отправлен. "
        f"Задание {receipt['job_id']}, операция {receipt['operation_id']}."
    )
    if check['failure_code']:
        reason += f" Предыдущая причина: {check['failure_code']}."
    if check['retry_at'] is not None:
        try:
            retry = datetime.fromtimestamp(check['retry_at'], tz=UTC).isoformat(timespec='seconds')
        except (ValueError, OverflowError, OSError):
            return reason
        reason += f" Следующий допуск не ранее {retry}."
    return reason

def _host(value):
 _text(value,253)
 if value!=value.lower().removeprefix('www.') or not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?',value):raise ValueError('Invalid supplier host')
 return value

def _digest(value):
 if type(value) is not str or not re.fullmatch('[0-9a-f]{64}',value):raise ValueError('Invalid hash')

@dataclass(frozen=True)
class ProductIdentity:
 kind:str
 code:str
 manufacturer:str
 descriptor:str=''
 features:tuple[tuple[str,str],...]=()
 def payload(self):
  if self.kind not in {'article','model'}:raise ValueError('Invalid identity kind')
  code=_text(self.code,512).strip();maker=_text(self.manufacturer,512,empty=self.kind=='model').strip()
  descriptor=_text(self.descriptor,2048,empty=self.kind=='article').strip()
  if type(self.features) is not tuple or any(type(v) is not tuple or len(v)!=2 for v in self.features):raise ValueError('Invalid identity features')
  features=tuple(sorted((_text(k,128),_text(v,512)) for k,v in self.features))
  if len(features)>64 or len({k for k,v in features})!=len(features):raise ValueError('Invalid identity features')
  # Article + maker is neutral; descriptors never silently repair another article.
  return dict(kind=self.kind,code=code,manufacturer=maker,descriptor=descriptor if self.kind=='model' else '',features=features if self.kind=='model' else ())
 @property
 def key(self):return hashlib.sha256(_json(self.payload()).encode()).hexdigest()

def identity_for_position(position):
 """Bound native article/maker cells, else exact model/descriptor; no buyer fields."""
 field=lambda k,default='':position.get(k,default) if isinstance(position,dict) else getattr(position,k,default)
 clean=lambda v:' '.join(str(v or '').split())
 name=clean(field('name'));mark=clean(field('type_mark'));evidence=field('source_evidence',{}) or {};reviews=field('review_fields',{}) or {}
 if type(evidence) is not dict or type(reviews) is not dict:raise ValueError('Invalid position source identity')
 cells=evidence.get('cells',{})
 if type(cells) is not dict:raise ValueError('Invalid native identity cells')
 maker=''
 if evidence.get('reader')=='native_pdf' and not any(k in reviews for k in ('name','type_mark','model','article','maker')):
  bound_mark=clean(' / '.join(dict.fromkeys(clean(cells.get(k)) for k in ('model','article') if clean(cells.get(k)))))
  if clean(cells.get('name'))==name and bound_mark==mark:
   maker=clean(cells.get('maker'))
   if clean(cells.get('article')) and maker:return ProductIdentity('article',clean(cells['article']),maker)
 descriptor=clean(field('full_name') or name)
 return ProductIdentity('model',mark or name,maker,descriptor)

@dataclass(frozen=True)
class ImageEvidence:
 observation_id:str
 source_url:str
 observed_at:float
 status:str
 sha256:str=''
 local_path:str=''
 size:int=0
 bucket:str=''
 key:str=''
 captured_at:float|None=None
 error:str=''
 context_evidence:dict|None=None
 def validate(self,observation):
  if self.observation_id!=observation.observation_id or _url(self.source_url)!=_url(observation.url) or self.observed_at!=observation.observed_at:raise ValueError('Image belongs to another observation')
  if self.status not in {'captured','missing','error'}:raise ValueError('Invalid image state')
  _text(self.error,2048,empty=True)
  if self.status=='captured':
   _digest(self.sha256)
   if not self.local_path and not (self.bucket and self.key):raise ValueError('Image reference missing')
   if type(self.size) is not int or not 0<self.size<=128*1024*1024:raise ValueError('Invalid image size')
   _stamp(self.captured_at)
   if self.captured_at<self.observed_at:raise ValueError('Image predates observation')
   if self.local_path:
    _text(self.local_path,2048);p=Path(self.local_path)
    if p.is_absolute() or '..' in p.parts:raise ValueError('Image reference must be owned relative path')
   if bool(self.bucket)!=bool(self.key):raise ValueError('Incomplete S3 reference')
   if self.bucket:
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]',_text(self.bucket,63)):raise ValueError('Invalid bucket')
    _text(self.key,2048)
    if self.key.startswith('/') or '..' in self.key.split('/') or any(c in self.key for c in ('?','#')):raise ValueError('Invalid S3 key')
  elif not self.error or self.sha256 or self.local_path or self.size or self.bucket or self.key or self.captured_at is not None:raise ValueError('Missing image needs error, not an old reference')
  if self.context_evidence is not None and (type(self.context_evidence) is not dict or len(_json(self.context_evidence))>32768):raise ValueError('Invalid context evidence')
  if self.context_evidence:
   if self.status!='captured':raise ValueError('Missing image cannot retain prior context')
   if 'url' in self.context_evidence and _url(self.context_evidence['url'])!=_url(self.source_url):raise ValueError('Context URL differs from image')
   if 'captured_at' in self.context_evidence and self.context_evidence['captured_at']!=self.captured_at:raise ValueError('Context date differs from image')
   if 'sha256' in self.context_evidence and self.context_evidence['sha256']!=self.sha256:raise ValueError('Context hash differs from image')

def validate_native_request_contract(value,identity,issuer):
 """Typed immutable producer intent; never infer roles from title/URL on refresh."""
 if value is None:return None
 fields={'version','identity_sha256','issuer','reader','model','article','mark','name','requested'}
 extended={'alternative_articles','alternative_names','alternatives_policy_sha256'}
 if type(value)is not dict:raise ValueError('Invalid native source contract')
 version=value.get('version')
 if set(value)!=(fields|extended if version=='native-source-constraints-v2'else fields)or version not in {'native-source-constraints-v1','native-source-constraints-v2'}or value['reader']!='native_pdf':raise ValueError('Invalid native source contract')
 if version=='native-source-constraints-v2':
  from ..models import normalize_alternatives
  articles=normalize_alternatives(value['alternative_articles'],article=True);names=normalize_alternatives(value['alternative_names'])
  if articles!=value['alternative_articles']or names!=value['alternative_names']:raise ValueError('Noncanonical alternatives')
  from .product_identity import policy_digest
  if value['alternatives_policy_sha256']!=policy_digest(identity,articles,names):raise ValueError('Invalid alternative policy binding')
 if value['identity_sha256']!=identity.key or value['issuer']!=issuer or issuer not in {'supplier_http','supplier_rendered'}:raise ValueError('Foreign native source contract')
 for key in ('model','article'):_text(value[key],512,empty=True)
 for key in ('mark','name','requested'):_text(value[key],2048)
 clean=lambda text:' '.join(text.split())
 mark=' / '.join(dict.fromkeys(clean(value[k]) for k in ('model','article') if clean(value[k])))
 if clean(value['mark'])!=mark or clean(value['name'])!=clean(value['requested']):raise ValueError('Unbound native source contract')
 if identity.kind=='article':
  if clean(value['article'])!=identity.code:raise ValueError('Wrong native article contract')
 elif clean(value['model'])!=identity.code or value['article']:raise ValueError('Wrong native model contract')
 if len(_json(value))>(32768 if version=='native-source-constraints-v2'else 8192):raise ValueError('Oversize native source contract')
 return json.loads(_json(value))

@dataclass(frozen=True)
class SourceObservation:
 observation_id:str
 identity:ProductIdentity
 supplier_host:str
 requested_url:str
 url:str
 observed_at:float
 issuer:str
 title:str
 manufacturer_code:str
 source_text:str
 source_sha256:str
 raw_amount:float|None
 currency:str
 vat:str
 sale_unit:str
 lot_quantity:float|None
 package_quantity:float|None
 purchase_terms:str
 availability:str
 state:str
 seller_name:str
 seller_inn:str
 image:ImageEvidence
 validation_version:str
 region_status:str='unknown'
 region_evidence:str=''
 in_moscow_region:bool|None=None
 unit_basis:dict|None=None
 unit_basis_reason:str=''
 native_request_contract:dict|None=None
 seller_evidence:dict|None=None
 unit_equivalence:dict|None=None
 purchase_row:dict|None=None
 primary_source:object=_PrimarySourceAbsent.VALUE
 def _validate_integrity(self):
  if not re.fullmatch('[0-9a-f]{32}',_text(self.observation_id,32)):raise ValueError('Invalid observation id')
  self.identity.payload();host=_host(self.supplier_host);requested=_url(self.requested_url);actual=_url(self.url)
  if any(not (urlsplit(u).hostname.removeprefix('www.')==host or urlsplit(u).hostname.endswith('.'+host)) for u in (requested,actual)):raise ValueError('Foreign source owner')
  _stamp(self.observed_at)
  if self.issuer not in {'supplier_http','supplier_rendered','approved_import'}:raise ValueError('Invalid producer issuer')
  for value in (self.title,self.currency,self.vat,self.sale_unit,self.validation_version):_text(value,2048)
  for value in (self.manufacturer_code,self.purchase_terms,self.seller_name,self.seller_inn):_text(value,8192,empty=True)
  _text(self.source_text,262144);_digest(self.source_sha256)
  if hashlib.sha256(self.source_text.encode()).hexdigest()!=self.source_sha256:raise ValueError('Source text hash mismatch')
  _amount(self.raw_amount,optional=True);_amount(self.lot_quantity,optional=True);_amount(self.package_quantity,optional=True)
  if self.raw_amount is not None:
   values=[]
   for match in re.finditer(r'(?<![\d.,])((?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,]\d{1,2})?)\s*(?:₽|руб(?:\.|лей|ля|ль)?|RUB|USD|EUR|\$|€)(?![^\W\d_])',self.source_text,re.I):
    values.append(float(re.sub(r'\s','',match[1]).replace(',','.')))
   if not any(math.isclose(v,self.raw_amount,rel_tol=1e-8,abs_tol=.005) for v in values):raise ValueError('Raw amount not present in source facts')
  if self.currency not in {'RUB','USD','EUR','unknown'} or self.vat not in {'included','excluded','unknown'}:raise ValueError('Invalid price interpretation')
  if self.availability not in {'in_stock','out_of_stock','on_order','unknown'} or self.state not in {'observed','review','identity_conflict','unpriced'}:raise ValueError('Invalid observation state')
  if self.region_status not in {'','unknown','confirmed','incompatible'} or type(self.region_evidence) is not str or len(self.region_evidence)>8192 or self.in_moscow_region is not None and type(self.in_moscow_region) is not bool:raise ValueError('Invalid regional source facts')
  self.image.validate(self)
  return requested,actual
 def payload(self):
  requested,actual=self._validate_integrity()
  from .purchase_preview import PREVIEW_REASONS
  if self.unit_basis_reason not in ('',*PREVIEW_REASONS) or self.unit_basis is not None and self.unit_basis_reason:raise ValueError('Invalid product preview reason')
  if self.unit_basis is not None:
   from .purchase_preview import valid_unit_basis
   from ..price_capture import _unit
   if (not valid_unit_basis(asdict(self),self.unit_basis)
       or _unit(self.sale_unit)!=self.unit_basis['sale_unit']
       or self.lot_quantity!=1 or self.package_quantity is not None):raise ValueError('Invalid product preview unit basis')
  if self.unit_equivalence is not None:
   from .factory_reference import validate_observation_proof
   validate_observation_proof(self.unit_equivalence,dict(url=actual,observed_at=self.observed_at,source_sha256=self.source_sha256,raw_amount=self.raw_amount,identity=self.identity.payload()))
  if self.purchase_row is not None:
   from .owned_purchase_row import verify
   if not verify(self.purchase_row,asdict(self)):raise ValueError('Invalid current purchase row')
  contract=validate_native_request_contract(self.native_request_contract,self.identity,self.issuer)
  if self.seller_evidence is not None:
   from ..requisites.supplier import validate_seller_evidence
   validate_seller_evidence(self.seller_evidence,product_url=actual,captured_at=self.observed_at)
   decision=self.seller_evidence['decision']
   if decision['status'] in {'role_confirmed','reference_accepted'}:
    accepted=[s for s in self.seller_evidence['sources'] if s['id'] in decision['resolved_source_ids']]
    if not any(s['raw_name']==self.seller_name and s['raw_inn']==self.seller_inn for s in accepted):raise ValueError('Seller fields differ from source evidence')
  result=asdict(self);result['identity']=self.identity.payload();result['requested_url']=requested;result['url']=actual
  if self.primary_source is _PrimarySourceAbsent.VALUE:result.pop('primary_source',None)
  else:validate_primary_source(self.primary_source)
  if self.seller_evidence is None:result.pop('seller_evidence',None)
  if self.unit_equivalence is None:result.pop('unit_equivalence',None)
  if self.purchase_row is None:result.pop('purchase_row',None)
  if contract is None:result.pop('native_request_contract',None)
  else:result['native_request_contract']=contract
  if self.raw_amount is not None and self.state=='observed':
   from ..source_quote import selected_price_text,firm_price_role_reason
   if firm_price_role_reason(selected_price_text(self.source_text,self.raw_amount),terms_text=self.purchase_terms):result['state']='review'
  return result

@dataclass(frozen=True)
class Acquisition:
 product_id:str
 token:str
 generation:int
 allowed:bool
 reason:str
 lease_until:float=0

@dataclass(frozen=True)
class RecordedRefresh:
 """One physical refresh of a specific catalogue head, with a durable journal ID."""

 product_id: str
 host: str
 url: str
 current_id: str
 operation_id: str
 attempted_at: float


class RecordedRefreshRefused(ValueError):
 """The refresh completed without evidence allowed to replace its starting head."""


RefreshCardKey = tuple[str, str, str]
_SCHEDULED_FRESHNESS_SECONDS = 24 * 60 * 60
# Use the existing two-minute transport probe interval for per-card retries.
_SCHEDULED_RETRY_SECONDS = 120


@dataclass(frozen=True)
class ScheduledRefreshSelection:
 """One catalogue snapshot of eligible cards and overdue cards waiting to retry."""

 cards: tuple[tuple[dict, dict], ...]
 retry_deferred: int


@dataclass(frozen=True)
class ScheduledRefreshCursor:
 """A scheduled position backed by the named native settlement."""

 key: RefreshCardKey
 job_id: str
 operation_id: str
 revision: int


@dataclass
class ScheduledRefreshAttempt:
 """In-process proof and hard fence for one exact scheduled reservation."""

 refresh: RecordedRefresh
 job_id: str
 confirm_hard: Callable[[], None]
 confirm_locked: Callable[[], None]
 check_hard: Callable[[], None]
 entered_adapter: bool = False
 soft_cutoff: bool = False
 settlement_revision: int | None = None


_RECORDED_REFRESH: ContextVar[
 tuple[CatalogueStore, RecordedRefresh, Callable[[], None] | None, Callable[[], None] | None,
       ScheduledRefreshAttempt | None] | None
] = ContextVar('catalogue_recorded_refresh', default=None)


@contextmanager
def recorded_refresh_scope(store: CatalogueStore, refresh: RecordedRefresh, *,
                           confirm_control: Callable[[], None] | None = None,
                           confirm_locked: Callable[[], None] | None = None,
                           scheduled: ScheduledRefreshAttempt | None = None) -> Iterator[None]:
 """Bind native publication to the reserved card and any owning dispatch fence."""
 if scheduled is not None and (scheduled.refresh != refresh or confirm_control is None
                               or confirm_locked is None):
  raise ValueError('Scheduled refresh requires its exact reservation and publication fence')
 token = _RECORDED_REFRESH.set((store, refresh, confirm_control, confirm_locked, scheduled))
 try:
  yield
 finally:
  _RECORDED_REFRESH.reset(token)


def enter_scheduled_refresh_adapter(store: CatalogueStore, job_id: str, url: str) -> None:
 """Witness the upcoming adapter call after the runner's final admission checks."""
 scope = _RECORDED_REFRESH.get()
 attempt = scope[4] if scope is not None and scope[0] is store else None
 if (attempt is None or attempt.entered_adapter or attempt.job_id != job_id
     or attempt.refresh.url != url):
  raise CatalogueConflict('Scheduled adapter entry does not match the reservation')
 attempt.entered_adapter = True


class CatalogueStore:
 def __init__(self,path):
  """Open the v1 catalogue and ensure its additive scheduled metadata tables exist."""
  self.path=Path(path);self.path.parent.mkdir(parents=True,exist_ok=True)
  try:
   with self._connection(True) as db:
    existing={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name!='sqlite_sequence'")}
    required={'meta','products','aliases','acquisitions','observations','heads','coverage','attempts'}
    if existing and not required.issubset(existing):raise CatalogueStoreError('Incomplete catalogue schema')
    schema='''
    CREATE TABLE IF NOT EXISTS meta(id INTEGER PRIMARY KEY CHECK(id=1),version INTEGER NOT NULL,revision INTEGER NOT NULL);
    INSERT OR IGNORE INTO meta VALUES(1,1,0);
    CREATE TABLE IF NOT EXISTS products(id TEXT PRIMARY KEY,identity TEXT NOT NULL,created_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS aliases(alias TEXT PRIMARY KEY,product_id TEXT NOT NULL,evidence TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS acquisitions(product_id TEXT PRIMARY KEY,token TEXT NOT NULL,generation INTEGER NOT NULL,owner TEXT NOT NULL,lease_until REAL NOT NULL,status TEXT NOT NULL,error TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS observations(id TEXT PRIMARY KEY,product_id TEXT NOT NULL,host TEXT NOT NULL,url TEXT NOT NULL,observed_at REAL NOT NULL,payload TEXT NOT NULL,revision INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS heads(product_id TEXT NOT NULL,host TEXT NOT NULL,url TEXT NOT NULL,current_id TEXT NOT NULL,last_good_id TEXT,PRIMARY KEY(product_id,host,url));
    CREATE TABLE IF NOT EXISTS coverage(product_id TEXT NOT NULL,host TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(product_id,host));
    CREATE TABLE IF NOT EXISTS attempts(id INTEGER PRIMARY KEY AUTOINCREMENT,product_id TEXT NOT NULL,host TEXT NOT NULL,url TEXT NOT NULL,attempted_at REAL NOT NULL,payload TEXT NOT NULL,revision INTEGER NOT NULL);
    '''
    if not existing:
     for statement in schema.split(';'):
      if statement.strip():db.execute(statement)
    meta=db.execute('SELECT version,revision FROM meta WHERE id=1').fetchone()
    if not meta or meta['version']!=VERSION or type(meta['revision']) is not int or meta['revision']<0:raise CatalogueStoreError('Unsupported or invalid catalogue metadata')
    db.execute('''CREATE TABLE IF NOT EXISTS scheduled_refresh_cursor(
     id INTEGER PRIMARY KEY CHECK(id=1), product_id TEXT NOT NULL, host TEXT NOT NULL,
     url TEXT NOT NULL, job_id TEXT NOT NULL, operation_id TEXT NOT NULL, revision INTEGER NOT NULL
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS scheduled_refresh_freshness(
     product_id TEXT NOT NULL, host TEXT NOT NULL, url TEXT NOT NULL,
     attempted_at REAL NOT NULL CHECK(typeof(attempted_at) = 'real' AND attempted_at > 0),
     confirmed_at REAL CHECK(confirmed_at IS NULL OR (typeof(confirmed_at) = 'real' AND confirmed_at > 0)),
     PRIMARY KEY(product_id,host,url)
    )''')
  except sqlite3.Error as error:raise CatalogueStoreError('Catalogue store unavailable or corrupt') from error
 @contextmanager
 def _connection(self,write=False):
  from .document_context import active_document_operation
  operation=active_document_operation()
  if operation is not None and getattr(operation,'store',None)is self and operation._transaction is not None:
   import threading
   if operation._transaction_thread is not threading.current_thread():raise CatalogueConflict('document_foreign_transaction')
   yield operation._transaction;return
  db=None
  try:
   db=sqlite3.connect(self.path,timeout=15,isolation_level=None);db.row_factory=sqlite3.Row
   db.execute('PRAGMA foreign_keys=ON');db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
   yield db
   if db.in_transaction:db.commit()
  except sqlite3.Error as error:
   if db is not None and db.in_transaction:db.rollback()
   raise CatalogueStoreError('Catalogue transaction failed') from error
  except BaseException:
   if db is not None and db.in_transaction:db.rollback()
   raise
  finally:
   if db is not None:db.close()
 def _revision(self,db):
  db.execute('UPDATE meta SET revision=revision+1 WHERE id=1');return db.execute('SELECT revision FROM meta WHERE id=1').fetchone()[0]
 def _decode(self,raw):
  try:
   result=json.loads(raw,parse_constant=lambda v: (_ for _ in ()).throw(ValueError('Nonfinite stored data')))
   if type(result) is not dict:raise ValueError('Nonobject stored record')
   return result
  except (ValueError,TypeError) as error:raise CatalogueStoreError('Invalid catalogue record') from error
 def _known(self,db,product_id):
  if not db.execute('SELECT 1 FROM products WHERE id=?',(product_id,)).fetchone():raise CatalogueConflict('Unknown catalogue product')
 def _identity_candidates(self,db,identity):
  """Server registry resolution, preserving all stored issuer IDs and payloads."""
  payload=identity.payload();key=identity.key;candidates={}
  alias=db.execute('SELECT product_id FROM aliases WHERE alias=?',(key,)).fetchone()
  for target in dict.fromkeys((key,alias[0] if alias else key)):
   row=db.execute('SELECT * FROM products WHERE id=?',(target,)).fetchone()
   if row:candidates[target]=row
   elif alias and target==alias[0]:raise CatalogueStoreError('Broken catalogue alias')
  from .manufacturer_aliases import REGISTRY,normalize
  maker=normalize(payload['manufacturer'])
  registry=next((entry for entry in REGISTRY if maker in {normalize(n) for n in entry.names}),None)
  if registry is not None:
   allowed={normalize(n) for n in registry.names}
   expected={k:v for k,v in payload.items() if k!='manufacturer'}
   # Narrow neutral identities only; no observation/history scan or key rewrite.
   rows=db.execute("SELECT * FROM products WHERE json_extract(identity,'$.kind')=? AND json_extract(identity,'$.code')=?",(payload['kind'],payload['code']))
   for row in rows:
    observed=self._identity(row['identity'],row['id'])
    if normalize(observed['manufacturer']) in allowed and {k:v for k,v in observed.items() if k!='manufacturer'}==expected:
     candidates[row['id']]=row
  return [candidates[k] for k in sorted(candidates)]
 def _ambiguous_identity(self,db,identity,candidates,revision):
  reason='В каталоге несколько записей с подтверждёнными эквивалентными названиями производителя; требуется разбор идентичности'
  ids=[r['id'] for r in candidates];hosts=set()
  for product_id in ids:
   hosts.update(r['host'] for r in db.execute('SELECT host FROM coverage WHERE product_id=?',(product_id,)))
  return dict(product_id='',identity=identity.payload(),created_at=None,known=True,revision=revision,
    heads=[],history=[],history_included=False,refresh_attempts=[],acquisition=None,
    identity_ambiguous=True,ambiguity_code='catalogue_identity_ambiguous',ambiguity_reason=reason,
    conflicting_product_ids=ids,coverage={host:dict(status='unknown',observed_at=None,
       reason=reason,code='catalogue_identity_ambiguous',product_presence='unknown') for host in sorted(hosts)})
 def acquire_unknown(self,identity,resources,*,owner,lease_seconds=120):
  payload=identity.payload();key=identity.key;hosts=tuple(dict.fromkeys(_host(h) for h in resources));_text(owner,256)
  if not hosts or len(hosts)>256 or type(lease_seconds) not in (int,float) or not 0<lease_seconds<=600:raise ValueError('Invalid acquisition allocation')
  with self._connection(True) as db:
   candidates=self._identity_candidates(db,identity)
   if len(candidates)>1:return Acquisition('','',0,False,'known_ambiguous')
   if candidates:return Acquisition(candidates[0]['id'],'',0,False,'known')
   now=time.time();token=uuid.uuid4().hex;until=now+lease_seconds
   db.execute('INSERT INTO products VALUES(?,?,?)',(key,_json(payload),now));db.execute('INSERT INTO acquisitions VALUES(?,?,?,?,?,?,?)',(key,token,1,owner,until,'running',''))
   for h in hosts:db.execute('INSERT INTO coverage VALUES(?,?,?)',(key,h,_json(dict(status='unknown',observed_at=None,reason='Not acquired',product_presence='unknown'))))
   self._revision(db);return Acquisition(key,token,1,True,'unknown_acquired',until)
 def acquire_missing(self,identity,resources,*,owner,expected_revision,mode,lease_seconds=120):
  """Explicit NEW allocation; never a read or historical frontier recovery.

  The server checks sufficiency against expected_revision before this CAS.
  A competing writer invalidates that decision rather than stealing its work.
  Source evidence, coverage, heads and dates are never rewritten here.
  """
  if type(mode) is not str or mode!='missing_data':raise ValueError('Explicit missing-data mode required')
  _text(owner,256);hosts=tuple(dict.fromkeys(_host(h) for h in resources))
  if (not hosts or len(hosts)>256 or type(expected_revision) is not int or expected_revision<0
      or type(lease_seconds) not in (int,float) or not math.isfinite(lease_seconds) or not 0<lease_seconds<=600):raise ValueError('Invalid missing-data allocation')
  with self._connection(True) as db:
   if db.execute('SELECT revision FROM meta WHERE id=1').fetchone()[0]!=expected_revision:
    return Acquisition('','',0,False,'snapshot_changed')
   candidates=self._identity_candidates(db,identity)
   if len(candidates)!=1:return Acquisition('','',0,False,'known_ambiguous' if candidates else 'unknown')
   product_id=candidates[0]['id']
   allocated={r['host'] for r in db.execute('SELECT host FROM coverage WHERE product_id=?',(product_id,))}
   if allocated!=set(hosts):return Acquisition(product_id,'',0,False,'resources_changed')
   a=db.execute('SELECT * FROM acquisitions WHERE product_id=?',(product_id,)).fetchone()
   now=time.time()
   if a and (a['owner']==owner or a['status']=='running' and a['lease_until']>now):
    return Acquisition(product_id,'',0,False,'owner_busy')
   if a and a['status'] not in {'running','failed','done','cancelled'}:
    return Acquisition(product_id,'',0,False,'not_claimable')
   token=uuid.uuid4().hex;generation=a['generation']+1 if a else 1;until=now+lease_seconds
   db.execute('INSERT OR REPLACE INTO acquisitions VALUES(?,?,?,?,?,?,?)',(product_id,token,generation,owner,until,'running',''))
   self._revision(db)
   return Acquisition(product_id,token,generation,True,'missing_data_acquired',until)
 def acquisition_owner_matches(self,product_id,*,owner,expected_identity,statuses=('running',)):
  """Private ownership audit; no tokens, mutation or supplier operations."""
  _text(owner,256)
  if type(statuses) is not tuple or not statuses or any(s not in {'running','done'} for s in statuses):raise ValueError('Invalid acquisition audit statuses')
  with self._connection() as db:
   candidates=self._identity_candidates(db,expected_identity)
   if len(candidates)!=1 or candidates[0]['id']!=product_id:return False
   row=db.execute('SELECT owner,status FROM acquisitions WHERE product_id=?',(product_id,)).fetchone()
   return bool(row and row['owner']==owner and row['status'] in statuses)
 def claim_acquisition(self,product_id,*,owner,lease_seconds=120,expected_owner=None,expected_identity=None):
  """Explicit durable worker recovery; never called by a known product READ."""
  _text(owner,256)
  if type(lease_seconds) not in (int,float) or not 0<lease_seconds<=600:raise ValueError('Invalid lease')
  with self._connection(True) as db:
   self._known(db,product_id);a=db.execute('SELECT * FROM acquisitions WHERE product_id=?',(product_id,)).fetchone()
   if not a or a['status']!='running' or a['lease_until']>time.time() or (expected_owner is not None and a['owner']!=expected_owner):return Acquisition(product_id,'',0,False,'not_claimable')
   if expected_identity is not None:
    candidates=self._identity_candidates(db,expected_identity)
    if len(candidates)!=1 or candidates[0]['id']!=product_id:return Acquisition(product_id,'',0,False,'identity_mismatch')
   token=uuid.uuid4().hex;generation=a['generation']+1;until=time.time()+lease_seconds
   db.execute('UPDATE acquisitions SET token=?,generation=?,owner=?,lease_until=? WHERE product_id=?',(token,generation,owner,until,product_id));self._revision(db)
   return Acquisition(product_id,token,generation,True,'worker_recovery',until)
 def with_expired_acquisitions(self,entries,callback,*,owner):
  """Private source migration guard; no claim/renew/token/generation mutation."""
  _text(owner,256)
  if type(entries) is not list or not entries:raise CatalogueConflict('Original allocations required')
  with self._connection(True) as db:
   seen=set()
   for entry in entries:
    product_id=entry['product_id'];identity=entry['identity']
    if product_id in seen:raise CatalogueConflict('Duplicate original allocation')
    seen.add(product_id);candidates=self._identity_candidates(db,identity)
    row=db.execute('SELECT * FROM acquisitions WHERE product_id=?',(product_id,)).fetchone()
    if (len(candidates)!=1 or candidates[0]['id']!=product_id or not row
        or row['owner']!=owner or row['generation']!=entry['generation']
        or row['status']!=entry['status'] or row['status'] not in ('running','done')
        or row['status']=='done' and not entry['complete']
        or row['status']=='running' and row['lease_until']>time.time()):raise CatalogueConflict('Original expired ownership required')
   return callback()
 def recovery_allocation(self,product_id,*,parent,identity,min_generation):
  """Read sealed-frontier allocation authority; never claim or renew."""
  with self._connection() as db:
   candidates=self._identity_candidates(db,identity);row=db.execute('SELECT * FROM acquisitions WHERE product_id=?',(product_id,)).fetchone()
   if (len(candidates)!=1 or candidates[0]['id']!=product_id or not row or row['owner']!=parent
       or row['status'] not in {'failed','running'} or type(row['generation']) is not int or row['generation']<min_generation
       or type(row['lease_until']) not in (int,float) or not math.isfinite(row['lease_until']) or row['lease_until']<0
       or row['status']=='running' and row['lease_until']>time.time()):raise CatalogueConflict('Failed or expired original allocation required')
   return dict(generation=row['generation'],allocation=dict(owner=parent,status=row['status'],lease_until=row['lease_until'],token_sha256=hashlib.sha256(row['token'].encode()).hexdigest()))
 def transfer_failed_recovery(self,entries,*,parent,child,expected_source_evidence=None,before_transfer=None):
  """Private prepared-child recovery; atomically validate all before transfer."""
  _text(parent,256);_text(child,256)
  if parent==child or type(entries) is not list or not entries:raise CatalogueConflict('Recovery allocation mapping required')
  with self._connection(True) as db:
   self._recovery_source_guard(db,expected_source_evidence)
   rows=[];seen=set();now=time.time()
   for entry in entries:
    product_id=entry['product_id'];identity=entry['identity']
    if type(entry.get('generation')) is not int or entry['generation']<1:raise CatalogueConflict('Recovery generation invalid')
    candidates=self._identity_candidates(db,identity);row=db.execute('SELECT * FROM acquisitions WHERE product_id=?',(product_id,)).fetchone()
    if (product_id in seen or len(candidates)!=1 or candidates[0]['id']!=product_id or not row):raise CatalogueConflict('Recovery identity differs')
    seen.add(product_id)
    evidence=entry.get('allocation')
    if evidence is not None:
     if (type(evidence) is not dict or set(evidence)!={'owner','status','lease_until','token_sha256'} or evidence['owner']!=parent or evidence['status'] not in {'failed','running'}
         or type(evidence['lease_until']) not in (int,float) or not math.isfinite(evidence['lease_until']) or evidence['lease_until']<0
         or type(evidence['token_sha256']) is not str or not re.fullmatch('[a-f0-9]{64}',evidence['token_sha256'])):raise CatalogueConflict('Recovery allocation evidence invalid')
     original=(row['owner']==parent and row['generation']==entry['generation'] and row['status']==evidence['status']
       and row['lease_until']==evidence['lease_until'] and hashlib.sha256(row['token'].encode()).hexdigest()==evidence['token_sha256']
       and type(row['lease_until']) in (int,float) and math.isfinite(row['lease_until']) and row['lease_until']>=0
       and (row['status']=='failed' or row['status']=='running' and row['lease_until']<=now))
    else:
     # Existing v1 plans retain failed-only semantics; never expand legacy proof.
     original=row['owner']==parent and row['status']=='failed' and row['generation']==entry['generation']
    replay=row['owner']==child and row['status']=='running' and row['generation']>=entry['generation']+1
    if not (original or replay):raise CatalogueConflict('Recovery ownership differs')
    rows.append((product_id,row,replay))
   if before_transfer is not None:before_transfer()
   admissions={};changed=False
   for product_id,row,replay in rows:
    if replay and row['lease_until']>now:
     admissions[product_id]=Acquisition(product_id,row['token'],row['generation'],True,'linked_recovery_replay',row['lease_until']);continue
    token=uuid.uuid4().hex;generation=row['generation']+1;until=now+120
    db.execute("UPDATE acquisitions SET token=?,generation=?,owner=?,lease_until=?,status='running',error='' WHERE product_id=?",(token,generation,child,until,product_id));changed=True
    admissions[product_id]=Acquisition(product_id,token,generation,True,'linked_recovery',until)
   if changed:self._revision(db)
   return admissions
 def with_recovery_admissions(self,admissions,callback,*,owner,expected_source_evidence=None):
  """No child runnable receipt before all transferred tokens remain current."""
  with self._connection(True) as db:
   self._recovery_source_guard(db,expected_source_evidence)
   if not admissions or any(self._current_acquisition(db,a,owner=owner) is None for a in admissions):raise CatalogueConflict('Recovery allocation no longer current')
   return callback()
 def with_acquisition(self,admission,callback,*,owner,expected_identity=None):
  """Catalogue then research CAS; callback must not reenter catalogue/publication."""
  _text(owner,256)
  with self._connection(True) as db:
   if not self._admitted(db,admission,admission.product_id):raise CatalogueConflict('Acquisition ownership lost')
   row=db.execute('SELECT owner FROM acquisitions WHERE product_id=?',(admission.product_id,)).fetchone()
   if row['owner']!=owner:raise CatalogueConflict('Acquisition owner differs from original job')
   if expected_identity is not None:
    candidates=self._identity_candidates(db,expected_identity)
    if len(candidates)!=1 or candidates[0]['id']!=admission.product_id:raise CatalogueConflict('Acquisition does not bind original row identity')
   return callback()
 def _current_acquisition(self,db,admission,*,owner=None):
  row=db.execute('SELECT * FROM acquisitions WHERE product_id=?',(admission.product_id,)).fetchone()
  return row if admission.allowed and row and row['status']=='running' and row['token']==admission.token and row['generation']==admission.generation and row['lease_until']>time.time() and (owner is None or row['owner']==owner) else None
 def _admitted(self,db,admission,product_id):
  return bool(admission.product_id==product_id and self._current_acquisition(db,admission))
 def validate_acquisition(self,admission,*,owner=None):
  """Fresh SQL capability read; validation never extends expiry or revision."""
  if owner is not None:_text(owner,256)
  with self._connection() as db:
   row=self._current_acquisition(db,admission,owner=owner)
   if row is None:return Acquisition(admission.product_id,'',0,False,'not_current')
   return Acquisition(admission.product_id,admission.token,admission.generation,True,'validated',row['lease_until'])
 def renew_acquisition(self,admission,*,lease_seconds=120,owner=None):
  if type(lease_seconds) not in (int,float) or not math.isfinite(lease_seconds) or not 0<lease_seconds<=600:raise ValueError('Invalid lease')
  if owner is not None:_text(owner,256)
  with self._connection(True) as db:
   if self._current_acquisition(db,admission,owner=owner) is None:return Acquisition(admission.product_id,'',0,False,'not_current')
   until=time.time()+lease_seconds
   db.execute('UPDATE acquisitions SET lease_until=? WHERE product_id=?',(until,admission.product_id));self._revision(db)
   return Acquisition(admission.product_id,admission.token,admission.generation,True,'renewed',until)
 def cancel_acquisition(self,admission,*,reason='Cancelled',owner=None):
  _text(reason,2048)
  if owner is not None:_text(owner,256)
  with self._connection(True) as db:
   if self._current_acquisition(db,admission,owner=owner) is None:return False
   db.execute('UPDATE acquisitions SET status=?,error=? WHERE product_id=?',('cancelled',reason,admission.product_id));self._revision(db);return True
 def finish_acquisition(self,admission,*,error='',owner=None,completion=None):
  _text(error,2048,empty=True)
  if owner is not None:_text(owner,256)
  from .acquisition_frontier import validate_completion_receipt,VerifiedCompletion,_COMPLETION_ISSUER
  if completion is not None and (type(completion) is not VerifiedCompletion or completion._issuer is not _COMPLETION_ISSUER):raise CatalogueConflict('Private completion issuer required')
  receipt=validate_completion_receipt(completion.payload) if completion is not None else None
  if receipt is not None and (error or owner!=receipt['job_id'] or receipt['product_id']!=admission.product_id or receipt['generation']!=admission.generation):
   raise CatalogueConflict('Completion allocation differs')
  with self._connection(True) as db:
   row=db.execute('SELECT * FROM acquisitions WHERE product_id=?',(admission.product_id,)).fetchone()
   matching=bool(admission.allowed and row and row['token']==admission.token and row['generation']==admission.generation and (owner is None or row['owner']==owner))
   if receipt is not None and matching and row['status']=='done':
    existing=self._completion(db,admission.product_id,row)
    if existing==receipt:return True
    raise CatalogueConflict('Immutable completion differs')
   if not matching or row['status']!='running' or row['lease_until']<=time.time():return False
   if receipt is not None:
    resources=[r['host'] for r in db.execute('SELECT host FROM coverage WHERE product_id=?',(admission.product_id,))]
    if set(resources)!=set(receipt['configured_hosts']):raise CatalogueConflict('Completion resource scope differs')
    # Lazy additive schema only at successful mint; never migrate a read/export.
    db.execute('CREATE TABLE IF NOT EXISTS acquisition_completions(product_id TEXT NOT NULL,generation INTEGER NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(product_id,generation))')
    existing=db.execute('SELECT payload FROM acquisition_completions WHERE product_id=? AND generation=?',(admission.product_id,admission.generation)).fetchone()
    encoded=_json(receipt)
    if existing and existing['payload']!=encoded:raise CatalogueConflict('Immutable completion differs')
    db.execute('INSERT OR IGNORE INTO acquisition_completions VALUES(?,?,?)',(admission.product_id,admission.generation,encoded))
   db.execute('UPDATE acquisitions SET status=?,error=? WHERE product_id=?',('failed' if error else 'done',error,admission.product_id));self._revision(db);return True
 def _completion(self,db,product_id,allocation):
  if not allocation or allocation['status']!='done' or allocation['error']:return None
  if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='acquisition_completions'").fetchone():return None
  row=db.execute('SELECT payload FROM acquisition_completions WHERE product_id=? AND generation=?',(product_id,allocation['generation'])).fetchone()
  if not row:return None
  try:
   from .acquisition_frontier import validate_completion_receipt
   if len(row['payload'].encode())>65536:raise ValueError('Completion exceeds bound')
   value=validate_completion_receipt(json.loads(row['payload']))
   if value['product_id']!=product_id or value['generation']!=allocation['generation'] or value['job_id']!=allocation['owner']:raise ValueError('Completion allocation differs')
   return value
  except (ValueError,TypeError,KeyError) as error:raise CatalogueStoreError('Stored completion invalid') from error
 def validate_completion_snapshot(self,snapshot,identities):
  """One read transaction rechecks allocation seals, not newer price heads."""
  with self._connection() as db:
   for identity in identities:
    product=snapshot.get('products',{}).get(identity.key)
    if not product or not product.get('acquisition_completion'):raise CatalogueConflict('completion_unknown')
    row=db.execute('SELECT * FROM acquisitions WHERE product_id=?',(product['product_id'],)).fetchone()
    current=self._completion(db,product['product_id'],row)
    if current!=product['acquisition_completion']:raise CatalogueConflict('completion_generation_changed')
 def validate_final_snapshot(self,snapshot,identities,*,local_terminals=None):
  """Financial output needs a terminal current allocation, not an exhaustion receipt.

  Read-only seal: identity, owner, generation and current price heads must still
  match the server snapshot. Missing certificates are not manufactured here.
  """
  owners={}
  with self._connection() as db:
   for identity in identities:
    product=snapshot.get('products',{}).get(identity.key)
    if not product or product.get('identity_ambiguous'):raise CatalogueConflict('final_identity_invalid')
    candidates=self._identity_candidates(db,identity)
    if len(candidates)!=1 or candidates[0]['id']!=product['product_id']:raise CatalogueConflict('final_identity_changed')
    row=db.execute('SELECT * FROM acquisitions WHERE product_id=?',(product['product_id'],)).fetchone()
    allocation=product.get('acquisition') or {}
    from .local_terminal import matches
    local=matches((local_terminals or {}).get(product['product_id']),product)
    if local:
     from .acquisition_source_intent import digest
     coverage={r['host']:self._coverage(r) for r in db.execute('SELECT * FROM coverage WHERE product_id=?',(product['product_id'],))}
     if digest(coverage)!=local_terminals[product['product_id']].coverage_sha256:raise CatalogueConflict('final_local_coverage_changed')
    if (not row or (not local and (row['status']!='done' or row['error'])) or not row['owner']
        or row['owner']!=product.get('acquisition_owner')
        or type(allocation.get('generation')) is not int or allocation['generation']<1
        or {k:row[k] for k in ('status','error','generation','lease_until')}!=allocation):
     raise CatalogueConflict('final_acquisition_not_terminal')
    current={(r['host'],r['url']):r['current_id'] for r in db.execute('SELECT host,url,current_id FROM heads WHERE product_id=?',(product['product_id'],))}
    frozen={(r['host'],r['url']):r['current']['observation_id'] for r in product['heads']}
    if current!=frozen:raise CatalogueConflict('final_source_heads_changed')
    owners[product['product_id']]=row['owner']
  return owners
 def validate_document_snapshot(self,snapshot,identities,operation):
  """Private approved-clone authority; never promote acquisition lifecycle."""
  from .document_context import DocumentOperation,_ISSUER
  if type(operation)is not DocumentOperation or operation._issuer is not _ISSUER or operation.store is not self:
   raise CatalogueConflict('document_private_authority_required')
  with self._connection()as db:
   if snapshot.get('revision')!=db.execute('SELECT revision FROM meta WHERE id=1').fetchone()[0]:raise CatalogueConflict('document_revision_changed')
   for identity in identities:
    product=snapshot.get('products',{}).get(identity.key)
    if not product or product.get('identity_ambiguous'):raise CatalogueConflict('document_identity_invalid')
    candidates=self._identity_candidates(db,identity)
    if len(candidates)!=1 or candidates[0]['id']!=product['product_id']:raise CatalogueConflict('document_identity_changed')
    operation.validates(self,product)
    row=db.execute('SELECT * FROM acquisitions WHERE product_id=?',(product['product_id'],)).fetchone()
    if not row or row['owner']!=product['acquisition_owner'] or {k:row[k]for k in ('status','error','generation','lease_until')}!=product['acquisition']:
     raise CatalogueConflict('document_owner_changed')
    current={(r['host'],r['url']):r['current_id']for r in db.execute('SELECT host,url,current_id FROM heads WHERE product_id=?',(product['product_id'],))}
    if current!={(r['host'],r['url']):r['current']['observation_id']for r in product['heads']}:raise CatalogueConflict('document_heads_changed')
  return True
 def add_alias(self,alias,target,*,observed_identity,source_url,observed_at,source_title):
  """Explicit source-backed title alias; code, maker and feature contradictions forbidden."""
  a=alias.payload();t=target.payload();o=observed_identity.payload();_url(source_url);_stamp(observed_at);_text(source_title,2048)
  if o!=t or any(a[k]!=t[k] for k in ('kind','code','manufacturer','features')):raise ValueError('Alias contradicts product identity')
  if alias.kind=='model' and alias.descriptor not in source_title:raise ValueError('Alias title not observed')
  with self._connection(True) as db:
   self._known(db,target.key)
   if alias.key!=target.key and db.execute('SELECT 1 FROM products WHERE id=?',(alias.key,)).fetchone():raise CatalogueConflict('Alias conflicts with existing canonical product')
   old=db.execute('SELECT product_id FROM aliases WHERE alias=?',(alias.key,)).fetchone()
   if old and old[0]!=target.key:raise CatalogueConflict('Ambiguous alias')
   db.execute('INSERT OR REPLACE INTO aliases VALUES(?,?,?)',(alias.key,target.key,_json(dict(identity=a,observed_identity=o,source_url=source_url,observed_at=observed_at,source_title=source_title))));self._revision(db)
 @acknowledged_append
 def append_observation(self,product_id,observation,*,acquisition=None,coverage_status=None,price_on_request=False,source_review=None,expected_head=None,confirm_point_locked=None):
  """Append an immutable owned observation after native identity/financial-source checks.

  Explicit known-card captures additionally require a durable same-operation
  input link. An owned quote-only statement is review metadata attached to
  the new unpriced observation in the same commit, never a financial value.
  A source-price review stores the raw observation and diagnostic atomically,
  without replacing an existing source head. A conditional base observation
  has neither a denomination nor any automatic purchase proof.
  Scheduled recorded refresh additionally fences its starting head and settles
  the refresh journal in the same commit as the accepted observation.
  Point photo publication also requires its exact starting head under the local write lock.
  """
  from .known_capture_intent import active_intent, is_point_capture, require_owned_observation_link
  require_owned_observation_link(self,product_id,observation.observation_id)
  payload=observation.payload()
  if observation.identity.key!=product_id:raise ValueError('Observation identity mismatch')
  encoded=_json(payload)
  if coverage_status is not None and coverage_status not in {'found','review'}:raise ValueError('Invalid observed coverage')
  if coverage_status=='found' and (payload['state']!='observed' or observation.raw_amount is None):raise ValueError('Found coverage needs current observed price')
  if type(price_on_request) is not bool or price_on_request and (
      coverage_status != 'review' or payload['state'] != 'unpriced' or observation.raw_amount is not None):
   raise ValueError('Quote-only coverage requires an unpriced observation')
  review = None
  if source_review is not None:
   from .owned_purchase_row import CONDITIONAL_BASE_REVIEW, conditional_observation_reason
   if (type(source_review) is not dict or source_review.get('code') not in {'model_output_invalid','price_or_unit_unconfirmed',CONDITIONAL_BASE_REVIEW}
       or not source_review.get('reason') or type(source_review['reason']) is not str
       or coverage_status != 'review' or payload['state'] != 'review'
       or acquisition is None or observation.raw_amount is None):
    raise ValueError('Invalid source-price review')
   if (source_review['code']==CONDITIONAL_BASE_REVIEW
       and conditional_observation_reason(payload)!=source_review['reason']):
    raise ValueError('Invalid conditional base-price review')
   review = safe_diagnostics([{**source_review, 'url': payload['url'],
       'observation_id': observation.observation_id, 'observed_at': observation.observed_at,
       'automatic_replay': False}])[0]
  scope = _RECORDED_REFRESH.get()
  refresh = scope[1] if scope is not None and scope[0] is self else None
  confirm_control = scope[2] if refresh is not None else None
  confirm_locked = scope[3] if refresh is not None else None
  scheduled = scope[4] if refresh is not None else None
  if confirm_control is not None:
   from .session import bounded_timeout
   confirm_control()  # Confirm remote ownership before taking the local write lock.
  with self._connection(True) as db:
   if confirm_locked is not None:
    confirm_locked()  # Preflight authority may have expired while SQLite waited.
   if confirm_control is not None:
    bounded_timeout(0)
   self._known(db,product_id)
   if acquisition is not None and not self._admitted(db,acquisition,product_id):return False
   if expected_head is not None:
    from .session import bounded_timeout
    if confirm_point_locked is None:raise ValueError('Selected card publication needs a locked fence')
    confirm_point_locked()  # A fresh bounded acknowledgement after the native writer was acquired.
    bounded_timeout(0)
    if acquisition is None or not self._card_head_matches(
        db,product_id,observation.supplier_host,observation.url,expected_head):
     raise CatalogueConflict('Selected card head changed before publication')
   if acquisition is not None and observation.observed_at<db.execute('SELECT created_at FROM products WHERE id=?',(product_id,)).fetchone()[0]:raise ValueError('Acquisition observation predates product admission')
   if not db.execute('SELECT 1 FROM coverage WHERE product_id=? AND host=?',(product_id,observation.supplier_host)).fetchone():raise ValueError('Unconfigured observation resource')
   if refresh is not None:
    self._guard_recorded_refresh(db, refresh, product_id, observation, price_on_request)
   old=db.execute('SELECT payload FROM observations WHERE id=?',(observation.observation_id,)).fetchone()
   if old:
    if old[0]!=encoded:raise CatalogueConflict('Immutable observation collision')
    return False
   revision=self._revision(db)
   db.execute('INSERT INTO observations VALUES(?,?,?,?,?,?,?)',(observation.observation_id,product_id,observation.supplier_host,payload['url'],observation.observed_at,encoded,revision))
   redirected=None
   if payload['requested_url']!=payload['url']:
    redirected=db.execute('SELECT h.*,o.observed_at FROM heads h JOIN observations o ON h.current_id=o.id WHERE h.product_id=? AND h.host=? AND h.url=?',(product_id,observation.supplier_host,payload['requested_url'])).fetchone()
    if review is None:
     if redirected and redirected['observed_at']>=observation.observed_at:return False
     if redirected:db.execute('DELETE FROM heads WHERE product_id=? AND host=? AND url=?',(product_id,observation.supplier_host,payload['requested_url']))
   head=db.execute('SELECT h.*,o.observed_at FROM heads h JOIN observations o ON h.current_id=o.id WHERE h.product_id=? AND h.host=? AND h.url=?',(product_id,observation.supplier_host,payload['url'])).fetchone()
   if review is not None and (head or redirected):
    previous=self._decode(db.execute('SELECT payload FROM coverage WHERE product_id=? AND host=?',(product_id,observation.supplier_host)).fetchone()[0])
    previous['diagnostics']=safe_diagnostics([*previous.get('diagnostics', [])[-31:], review])
    db.execute('UPDATE coverage SET payload=? WHERE product_id=? AND host=?',(_json(previous),product_id,observation.supplier_host))
    return True
   if head and head['observed_at']>=observation.observed_at:return False
   good=payload['state']=='observed' and observation.raw_amount is not None
   last=observation.observation_id if good else head['last_good_id'] if head else redirected['last_good_id'] if redirected else None
   db.execute('INSERT OR REPLACE INTO heads VALUES(?,?,?,?,?)',(product_id,observation.supplier_host,payload['url'],observation.observation_id,last))
   if coverage_status:
    from .purchase_preview import preview_reason_text
    reason=preview_reason_text(observation.unit_basis_reason) if coverage_status=='review' else ''
    coverage=dict(status=coverage_status,observed_at=observation.observed_at,reason=reason or 'Source observation recorded',product_presence='observed',observation_id=observation.observation_id)
    if price_on_request:
     from ..source_quote import PRICE_ON_REQUEST_REASON
     coverage.update(reason=PRICE_ON_REQUEST_REASON, diagnostics=[dict(
         code='price_on_request', url=payload['url'], reason=PRICE_ON_REQUEST_REASON,
         observation_id=observation.observation_id, observed_at=observation.observed_at)])
    if review is not None:
     coverage.update(reason=review['reason'], diagnostics=[review])
    coverage=_json(coverage)
    prior=self._decode(db.execute('SELECT payload FROM coverage WHERE product_id=? AND host=?',(product_id,observation.supplier_host)).fetchone()[0])
    if not prior.get('observed_at') or observation.observed_at>=prior['observed_at']:db.execute('UPDATE coverage SET payload=? WHERE product_id=? AND host=?',(coverage,product_id,observation.supplier_host))
   if refresh is not None:
    self._settle_recorded_refresh(db, refresh, outcome='observed', reason='',
                                  observation_id=observation.observation_id, source_url=observation.url,
                                  scheduled=scheduled if scheduled is not None and scheduled.entered_adapter else None)
   if confirm_control is not None or expected_head is not None:
    bounded_timeout(0)  # A locally observed stop rolls back the entire native transaction.
   if is_point_capture(active_intent()):
    require_owned_observation_link(self,product_id,observation.observation_id)
   return True

 def _recorded_head(self, db, refresh: RecordedRefresh):
  """Read the exact source pointer and its clock under the caller's transaction."""
  return db.execute(
      'SELECT h.current_id,o.observed_at FROM heads h JOIN observations o ON h.current_id=o.id '
      'WHERE h.product_id=? AND h.host=? AND h.url=?',
      (refresh.product_id, refresh.host, refresh.url),
  ).fetchone()

 def _guard_recorded_refresh(self, db, refresh: RecordedRefresh, product_id: str,
                             observation: SourceObservation, price_on_request: bool):
  """Check source, head CAS and positive price or confirmed quote-only state before writes."""
  if (product_id, observation.supplier_host, observation.requested_url, observation.observation_id) != (
      refresh.product_id, refresh.host, refresh.url, refresh.operation_id):
   raise RecordedRefreshRefused('refresh_identity_unconfirmed')
  head = self._recorded_head(db, refresh)
  if head is None or head['current_id'] != refresh.current_id or observation.observed_at <= head['observed_at']:
   raise RecordedRefreshRefused('refresh_head_changed')
  if observation.observed_at < refresh.attempted_at:
   raise RecordedRefreshRefused('refresh_stale_observation')
  if observation.url != refresh.url and db.execute(
      'SELECT 1 FROM heads WHERE product_id=? AND host=? AND url=?',
      (product_id, refresh.host, observation.url),
  ).fetchone():
   raise RecordedRefreshRefused('refresh_head_changed')
  if observation.state == 'identity_conflict':
   raise RecordedRefreshRefused('refresh_identity_unconfirmed')
  if observation.availability == 'out_of_stock':
   raise RecordedRefreshRefused('refresh_out_of_stock')
  if not price_on_request and (observation.state != 'observed' or observation.raw_amount is None):
   raise RecordedRefreshRefused('no_new_owned_facts')

 def _read_recorded_refresh_attempt(self, db, refresh: RecordedRefresh, *, operation_only: bool = False):
  """Read the newest scheduled attempt for a card or for one exact operation."""
  query = ("SELECT * FROM attempts WHERE product_id=? AND host=? AND url=? "
           "AND json_type(payload,'$.recorded_refresh') IS NOT NULL")
  params = (refresh.product_id, refresh.host, refresh.url)
  if operation_only:
   query += " AND json_extract(payload,'$.recorded_refresh.operation_id')=?"
   params += (refresh.operation_id,)
  row = db.execute(query + ' ORDER BY id DESC LIMIT 1', params).fetchone()
  return self._stored_attempt(row) if row is not None else None

 def read_recorded_refresh_attempt(self, refresh: RecordedRefresh) -> dict | None:
  """Read durable admission or settlement for the nominated operation and starting head."""
  with self._connection() as db:
   attempt = self._read_recorded_refresh_attempt(db, refresh, operation_only=True)
   if attempt is not None and attempt['recorded_refresh']['current_id'] != refresh.current_id:
    raise CatalogueConflict('Recorded refresh starting observation differs')
   return attempt

 def _read_scheduled_refresh_cursor(self, db: sqlite3.Connection) -> ScheduledRefreshCursor | None:
  """Decode the singleton and verify its exact native settlement in this snapshot."""
  row = db.execute('SELECT * FROM scheduled_refresh_cursor WHERE id=1').fetchone()
  if row is None:
   return None
  product_id, host, url = row['product_id'], row['host'], row['url']
  job_id, operation_id, revision = row['job_id'], row['operation_id'], row['revision']
  try:
   _digest(product_id)
   _host(host)
   if (_url(url) != url or not re.fullmatch(r'[a-f0-9]{12}', job_id)
       or not re.fullmatch(r'[a-f0-9]{32}', operation_id)
       or type(revision) is not int or revision <= 0):
    raise ValueError('Invalid scheduled refresh cursor')
  except (TypeError, ValueError) as error:
   raise CatalogueStoreError('Invalid scheduled refresh cursor') from error
  stored = db.execute(
      'SELECT * FROM attempts WHERE product_id=? AND host=? AND url=? AND revision=?',
      (product_id, host, url, revision),
  ).fetchone()
  event = self._stored_attempt(stored).get('recorded_refresh') if stored is not None else None
  if not event or event['state'] != 'settled' or event['operation_id'] != operation_id:
   raise CatalogueStoreError('Scheduled refresh cursor settlement missing')
  return ScheduledRefreshCursor((product_id, host, url), job_id, operation_id, revision)

 def confirm_scheduled_refresh_settlement(self, attempt: ScheduledRefreshAttempt) -> bool:
  """Reconcile a lost write acknowledgement by the original IDs without writing or replaying."""
  refresh = attempt.refresh
  with self._connection() as db:
   saved = self._read_recorded_refresh_attempt(db, refresh, operation_only=True)
   if (saved is None or saved['recorded_refresh']['state'] != 'settled'
       or saved['recorded_refresh']['current_id'] != refresh.current_id):
    return False
   if attempt.settlement_revision is None:
    return True  # A non-advancing v1 settlement needs no cursor proof.
   expected = ScheduledRefreshCursor((refresh.product_id, refresh.host, refresh.url), attempt.job_id,
                                     refresh.operation_id, attempt.settlement_revision)
   return (saved['catalogue_attempt_revision'] == expected.revision
           and self._read_scheduled_refresh_cursor(db) == expected)

 def _has_pending_card_operation(self, db, refresh: RecordedRefresh) -> bool:
  """Read unresolved ordinary claims for this card without changing their state."""
  rows = db.execute(
      "SELECT * FROM attempts WHERE product_id=? AND host=? AND url=? "
      "AND json_type(payload,'$.card_operation') IS NOT NULL ORDER BY id",
      (refresh.product_id, refresh.host, refresh.url),
  )
  states = {}
  for row in rows:
   event = self._stored_attempt(row)['card_operation']
   states[event['operation_id']] = event['state']
  return 'pending' in states.values()

 def begin_recorded_refresh(self, refresh: RecordedRefresh):
  """Fence the scheduled capture and refuse unresolved ordinary or scheduled work."""
  _digest(refresh.product_id)
  _host(refresh.host)
  _url(refresh.url)
  _stamp(refresh.attempted_at)
  if any(type(value) is not str or re.fullmatch(r'[a-f0-9]{32}', value) is None
         for value in (refresh.current_id, refresh.operation_id)):
   raise ValueError('Invalid recorded refresh identity')
  with self._connection(True) as db:
   head = self._recorded_head(db, refresh)
   if head is None or head['current_id'] != refresh.current_id:
    return 'refresh_head_changed'
   latest = self._read_recorded_refresh_attempt(db, refresh)
   if latest is not None and latest['recorded_refresh']['state'] == 'pending':
    return 'refresh_prior_operation_unknown'
   if self._has_pending_card_operation(db, refresh):
    return 'refresh_prior_operation_unknown'
   if self._read_recorded_refresh_attempt(db, refresh, operation_only=True) is not None:
    return 'refresh_operation_already_recorded'
   self._write_recorded_refresh(db, refresh, state='pending', outcome='unknown',
                                reason='refresh_capture_pending')
  return ''

 def has_pending_recorded_refresh(self) -> bool:
  """Find unresolved refresh intent without granting permission to replay or discard it."""
  states = {}
  with self._connection() as db:
   rows = db.execute("SELECT * FROM attempts WHERE json_type(payload,'$.recorded_refresh') IS NOT NULL ORDER BY id")
   for row in rows:
    event = self._stored_attempt(row)['recorded_refresh']
    states[row['product_id'], row['host'], row['url'], event['operation_id']] = event['state']
  return 'pending' in states.values()

 def _write_recorded_refresh(self, db: sqlite3.Connection, refresh: RecordedRefresh, *, state: str, outcome: str, reason: str,
                             observation_id: str | None = None, source_url: str | None = None,
                             supplier_timeout: dict | None = None, capture_failure: dict | None = None) -> int:
  """Write one v1 event and return its native revision in the caller's transaction."""
  event = dict(version=1, state=state, operation_id=refresh.operation_id, current_id=refresh.current_id)
  result = dict(outcome=outcome, reason=reason, observation_id=observation_id, source_url=source_url,
                recorded_refresh=event)
  if supplier_timeout is not None:
   from .failure_policy import validate_supplier_timeout_payload
   validate_supplier_timeout_payload(supplier_timeout, event, outcome=outcome, reason=reason)
   result['supplier_timeout'] = supplier_timeout
  if capture_failure is not None:
   from .failure_policy import validate_recorded_capture_failure
   if state != 'settled':
    raise ValueError('Capture failure detail requires a settled refresh')
   validate_recorded_capture_failure(capture_failure, operation_id=refresh.operation_id,
                                     outcome=outcome, reason=reason)
   result['capture_failure'] = capture_failure
  revision = self._revision(db)
  db.execute('INSERT INTO attempts(product_id,host,url,attempted_at,payload,revision) VALUES(?,?,?,?,?,?)',
             (refresh.product_id, refresh.host, refresh.url, refresh.attempted_at, _json(result), revision))
  return revision

 def _settle_recorded_refresh(self, db: sqlite3.Connection, refresh: RecordedRefresh, *, outcome: str, reason: str,
                              observation_id: str | None = None, source_url: str | None = None,
                              supplier_timeout: dict | None = None, capture_failure: dict | None = None,
                              scheduled: ScheduledRefreshAttempt | None = None) -> None:
  """Settle the reservation and commit scheduled timing with its fenced native result."""
  attempt = self._read_recorded_refresh_attempt(db, refresh, operation_only=True)
  event = attempt['recorded_refresh'] if attempt is not None else None
  if event is None or event['state'] != 'pending' or event['current_id'] != refresh.current_id:
   raise CatalogueConflict('Recorded refresh claim is unavailable')
  revision = self._write_recorded_refresh(db, refresh, state='settled', outcome=outcome, reason=reason,
                                          observation_id=observation_id, source_url=source_url,
                                          supplier_timeout=supplier_timeout, capture_failure=capture_failure)
  if scheduled is not None:
   if (scheduled.refresh != refresh or not scheduled.entered_adapter
       or not re.fullmatch(r'[a-f0-9]{12}', scheduled.job_id) or _url(refresh.url) != refresh.url
       or (outcome == 'observed') != (source_url is not None and observation_id == refresh.operation_id)
       or (outcome != 'cancelled' if scheduled.soft_cutoff else
           outcome not in {'observed', 'network_error', 'parse_error', 'unknown'})):
    raise CatalogueConflict('Scheduled refresh settlement does not match the adapter entry')
   db.execute('''INSERT INTO scheduled_refresh_cursor
       (id,product_id,host,url,job_id,operation_id,revision) VALUES(1,?,?,?,?,?,?)
       ON CONFLICT(id) DO UPDATE SET product_id=excluded.product_id,host=excluded.host,
       url=excluded.url,job_id=excluded.job_id,operation_id=excluded.operation_id,
       revision=excluded.revision''',
       (refresh.product_id, refresh.host, refresh.url, scheduled.job_id, refresh.operation_id, revision))
   self._save_scheduled_refresh_freshness(
       db, refresh, confirmed_url=source_url if outcome == 'observed' else None,
   )
   scheduled.settlement_revision = revision
   scheduled.check_hard()

 def _save_scheduled_refresh_freshness(self, db: sqlite3.Connection, refresh: RecordedRefresh, *,
                                       confirmed_url: str | None) -> None:
  """Mark the attempted card, confirming only an accepted native observation.

  A proved redirect moves the timing to the resulting head. The journal and
  cursor retain the original requested URL for settlement reconciliation.
  """
  current_url = _url(confirmed_url) if confirmed_url is not None else refresh.url
  confirmed_at = time.time() if confirmed_url is not None else None
  key = (refresh.product_id, refresh.host, current_url)
  db.execute('''INSERT INTO scheduled_refresh_freshness
      (product_id,host,url,attempted_at,confirmed_at) VALUES(?,?,?,?,?)
      ON CONFLICT(product_id,host,url) DO UPDATE SET attempted_at=excluded.attempted_at,
      confirmed_at=COALESCE(excluded.confirmed_at,scheduled_refresh_freshness.confirmed_at)''',
      (*key, refresh.attempted_at, confirmed_at))
  if current_url != refresh.url:
   db.execute('DELETE FROM scheduled_refresh_freshness WHERE product_id=? AND host=? AND url=?',
              (refresh.product_id, refresh.host, refresh.url))

 def record_refresh_attempt(self,product_id,host,url,*,attempted_at,outcome,reason='',observation_id=None,acquisition=None,
                            recorded_refresh: RecordedRefresh | None = None, supplier_timeout: dict | None = None, capture_failure: dict | None = None,
                            scheduled: ScheduledRefreshAttempt | None = None, photo_deferral: dict | None = None,
                            close_point_presend: bool = False, point_intent=None):
  """Journal a witnessed result and atomically settle a scoped point deferral when requested."""
  _host(host);url=_url(url);_stamp(attempted_at);_text(reason,2048,empty=True)
  if outcome not in {'observed','network_error','parse_error','account_error','cancelled','unknown'}:raise ValueError('Invalid refresh outcome')
  if (outcome=='observed')!=(observation_id is not None):raise ValueError('Observed attempt needs actual observation')
  if (supplier_timeout is not None or capture_failure is not None) and recorded_refresh is None:
   raise ValueError('Failure detail requires a recorded refresh')
  if type(close_point_presend) is not bool or close_point_presend and photo_deferral is None:
   raise ValueError('Selected photo closure requires its own deferral')
  if point_intent is not None and not close_point_presend:
   raise ValueError('Explicit selected photo closure requires proved deferral')
  if photo_deferral is not None:
   if recorded_refresh is not None or scheduled is not None or outcome != 'unknown' or acquisition is None:
    raise ValueError('Selected photo deferral requires an ordinary owned acquisition')
   photo_deferral=selected_photo_deferral(photo_deferral,host,attempted_at)
   reason=selected_photo_deferral_reason(photo_deferral)
  if scheduled is not None:
   if scheduled.refresh != recorded_refresh or not scheduled.entered_adapter:
    raise ValueError('Scheduled progress requires the admitted operation')
   scheduled.confirm_hard()
  with self._connection(True) as db:
   if scheduled is not None:
    scheduled.confirm_locked()
   if recorded_refresh is not None:
    if (type(recorded_refresh) is not RecordedRefresh or acquisition is not None or observation_id is not None
        or (product_id, host, url, attempted_at) != (recorded_refresh.product_id, recorded_refresh.host,
                                                     recorded_refresh.url, recorded_refresh.attempted_at)):
     raise ValueError('Recorded refresh failure binding differs')
    self._settle_recorded_refresh(db, recorded_refresh, outcome=outcome, reason=reason,
                                  supplier_timeout=supplier_timeout, capture_failure=capture_failure,
                                  scheduled=scheduled)
    return
   if acquisition is not None and not self._admitted(db,acquisition,product_id):raise CatalogueConflict('Acquisition ownership lost before proof attempt publication')
   self._known(db,product_id)
   if not db.execute('SELECT 1 FROM coverage WHERE product_id=? AND host=?',(product_id,host)).fetchone() or not (urlsplit(url).hostname.removeprefix('www.')==host or urlsplit(url).hostname.endswith('.'+host)):raise ValueError('Unconfigured refresh resource')
   source_url=None
   if observation_id:
    row=db.execute('SELECT * FROM observations WHERE id=? AND product_id=? AND host=?',(observation_id,product_id,host)).fetchone()
    if not row:raise ValueError('Refresh observation missing')
    source=self._observation(row)
    if url not in {source['url'],source['requested_url']}:raise ValueError('Refresh source URL not related to attempt')
    source_url=source['url']
   payload=dict(outcome=outcome,reason=reason,observation_id=observation_id,source_url=source_url)
   if photo_deferral is not None:
    # Bind the deferral to the same reservation before an optional point-only closure.
    if not self._current_acquisition(db,acquisition,owner=photo_deferral['job_id']):
     raise CatalogueConflict('Selected photo deferral job ownership differs')
    operation_id=photo_deferral['operation_id']
    binding=self._point_reservation_evidence(acquisition,photo_deferral['job_id'],url,operation_id,point_intent)
    bound=False
    for row in db.execute('SELECT payload FROM attempts WHERE product_id=? AND host=? AND url=? ORDER BY id DESC',(product_id,host,url)):
     previous=self._decode(row['payload'])
     if (previous.get('selected_photo_deferred') or {}).get('operation_id')==operation_id:
      raise CatalogueConflict('Selected photo deferral already saved')
     operation=previous.get('card_operation')
     if operation and operation.get('operation_id')==operation_id:
      bound=(operation.get('state')=='pending' and operation.get('evidence')==binding)
      break
    if not bound:raise CatalogueConflict('Selected photo deferral operation binding differs')
    payload['selected_photo_deferred']=photo_deferral
   revision=self._revision(db);db.execute('INSERT INTO attempts(product_id,host,url,attempted_at,payload,revision) VALUES(?,?,?,?,?,?)',(product_id,host,url,attempted_at,_json(payload),revision))
   if close_point_presend:
    self._close_selected_card_presend(db, acquisition, host, url, owner=photo_deferral['job_id'],
                                      operation_id=photo_deferral['operation_id'], reason=photo_deferral['check']['reason_code'],
                                      point_intent=point_intent)

 def _point_reservation_evidence(self,acquisition,owner,url,operation_id,point_intent):
  """Derive the exact unstarted journal binding for ordinary or explicitly owned child closure."""
  binding=dict(selected_photo_job_id=owner,generation=acquisition.generation)
  if point_intent is not None:
   from .known_capture_intent import KnownCaptureRefused, is_point_capture
   if not is_point_capture(point_intent):raise CatalogueConflict('Explicit photo closure authority differs')
   try:
    binding['explicit_new_intent']=point_intent.point_child_evidence(self,owner,acquisition.product_id,url,operation_id)
   except KnownCaptureRefused as error:
    raise CatalogueConflict('Explicit photo closure subject differs') from error
  return binding

 def close_cancelled_selected_card(self, acquisition, host, url, *, owner, operation_id, point_intent=None):
  """Close an acknowledged point reservation after the caller confirms cancellation before navigation."""
  with self._connection(True) as db:
   self._close_selected_card_presend(db, acquisition, host, url, owner=owner, operation_id=operation_id,
                                     reason='selected_card_cancelled',point_intent=point_intent)

 def _close_selected_card_presend(self, db, acquisition, host, url, *, owner, operation_id, reason, point_intent=None):
  """Append a no-send resolution only for an untouched reservation of this native owner and generation."""
  if reason not in {'selected_card_cancelled', 'supplier_cooldown', 'supplier_probe_in_progress'}:
   raise ValueError('Invalid selected card pre-send reason')
  if not self._current_acquisition(db, acquisition, owner=owner):
   raise CatalogueConflict('Acquisition ownership lost before selected card closure')
  key=(acquisition.product_id,host,url,operation_id)
  row=db.execute("SELECT * FROM attempts WHERE product_id=? AND host=? AND url=? "
                 "AND json_extract(payload,'$.card_operation.operation_id')=? ORDER BY id DESC LIMIT 1",key).fetchone()
  operation=self._stored_attempt(row).get('card_operation') if row else None
  binding=self._point_reservation_evidence(acquisition,owner,url,operation_id,point_intent)
  if (not operation or operation['state']!='pending' or operation['evidence']!=binding
      or db.execute('SELECT 1 FROM observations WHERE id=?',(operation_id,)).fetchone() is not None):
   raise CatalogueConflict('Selected card pre-send closure binding differs')
  value=dict(version=1,operation_id=operation_id,state='resolved',
             evidence=dict(binding,basis='selected_card_proven_presend',reason_code=reason,request_sent=False))
  payload=dict(outcome='unknown',reason='Selected card operation closed before send',
               observation_id=None,source_url=None,card_operation=value)
  db.execute('INSERT INTO attempts(product_id,host,url,attempted_at,payload,revision) VALUES(?,?,?,?,?,?)',
             (*key[:3],time.time(),_json(payload),self._revision(db)))
 def card_operation(self,product_id,host,url,*,operation_id,acquisition=None,evidence=None,resolve=False,new_intent=None,expected_observation_id=None):
  """Reserve or resolve a native operation; explicit point reservations also compare the current head."""
  _host(host);url=_url(url);_digest(product_id)
  if type(operation_id) is not str or not re.fullmatch('[0-9a-f]{32}',operation_id):raise ValueError('Invalid card operation')
  if type(resolve) is not bool:raise ValueError('Invalid card operation transition')
  evidence=evidence or {}
  if type(evidence) is not dict or len(_json(evidence).encode())>8192:raise ValueError('Invalid card operation evidence')
  with self._connection(True) as db:
   self._known(db,product_id)
   if acquisition is not None and not self._admitted(db,acquisition,product_id):raise CatalogueConflict('Acquisition ownership lost before card admission')
   point_intent=False
   if new_intent is not None:
    from .known_capture_intent import is_point_capture
    point_intent=is_point_capture(new_intent)
   if point_intent and expected_observation_id is None:
    raise ValueError('Explicit selected photo requires its approved current head')
   if expected_observation_id is not None:
    if resolve or (new_intent is not None and not point_intent) or acquisition is None:
     raise ValueError('Current head binding requires selected card admission')
    if not self._card_head_matches(db, product_id, host, url, expected_observation_id):
     return dict(allowed=False,pending=[],reason='selected_card_stale')
    if point_intent:
     approved=new_intent.point_selection(self,acquisition,host,url,operation_id,expected_observation_id)
     # The preceding native lease allocation advances the approved revision once.
     if db.execute('SELECT revision FROM meta WHERE id=1').fetchone()[0]!=approved+1:
      return dict(allowed=False,pending=[],reason='selected_card_stale')
   if not db.execute('SELECT 1 FROM coverage WHERE product_id=? AND host=?',(product_id,host)).fetchone() or not (urlsplit(url).hostname.removeprefix('www.')==host or urlsplit(url).hostname.endswith('.'+host)):raise ValueError('Foreign card operation')
   states={}
   for row in db.execute('SELECT payload FROM attempts WHERE product_id=? AND host=? AND url=? ORDER BY id',(product_id,host,url)):
    item=self._decode(row['payload']).get('card_operation')
    if item is not None:
     if type(item) is not dict or item.get('version')!=1 or item.get('state') not in {'pending','resolved'} or not re.fullmatch('[0-9a-f]{32}',str(item.get('operation_id',''))):raise CatalogueStoreError('Invalid native card operation journal')
     states[item['operation_id']]=item
   pending=[v for v in states.values() if v['state']=='pending']
   if new_intent is not None:
    if db.execute('SELECT 1 FROM observations WHERE id=?',(operation_id,)).fetchone():raise CatalogueConflict('Explicit capture operation already exists')
    for existing in db.execute('SELECT payload FROM attempts'):
     prior=self._decode(existing['payload']).get('card_operation')
     if prior and prior.get('operation_id')==operation_id:raise CatalogueConflict('Explicit capture operation already exists')
    if resolve:raise CatalogueConflict('Explicit capture intent cannot resolve history')
    from .document_context import _authorize_new_capture
    evidence=dict(evidence,explicit_new_intent=_authorize_new_capture(new_intent,self,product_id,host,url,operation_id,pending))
   elif not resolve and pending:return dict(allowed=False,pending=pending)
   if resolve:
    if operation_id not in states or states[operation_id]['state']!='pending':return dict(allowed=True,pending=pending)
    if evidence.get('basis')=='observation':
     row=db.execute('SELECT * FROM observations WHERE id=? AND product_id=? AND host=?',(operation_id,product_id,host)).fetchone()
     if row is None:raise CatalogueConflict('Card resolution observation missing')
     observation=self._observation(row)
     if url not in {observation['requested_url'],observation['url']}:raise CatalogueConflict('Card resolution observation differs')
    elif evidence.get('basis')=='proven_presend':
     from .catalogue import definitely_presend
     if not definitely_presend(evidence.get('events',[])):raise ValueError('Card pre-send resolution unproven')
    else:raise ValueError('Card outcome is still uncertain')
   value=dict(version=1,operation_id=operation_id,state='resolved' if resolve else 'pending',evidence=evidence)
   revision=self._revision(db);stamp=time.time()
   payload=dict(outcome='unknown',reason='Native card operation '+value['state'],observation_id=None,source_url=None,card_operation=value)
   db.execute('INSERT INTO attempts(product_id,host,url,attempted_at,payload,revision) VALUES(?,?,?,?,?,?)',(product_id,host,url,stamp,_json(payload),revision))
   return dict(allowed=True,pending=[])
 def ordinary_card_checkpoint_product(self,identity,admission,*,owner,host,url,operation_id):
  """Resolve the original row and verify its exact reservation in one live read snapshot."""
  url=_url(url)
  with self._connection() as db:
   candidates=self._identity_candidates(db,identity)
   if len(candidates)!=1 or not self._current_acquisition(db,admission,owner=owner):
    raise CatalogueConflict('Ordinary card checkpoint has no current catalogue owner')
   product_id=candidates[0]['id']
   if product_id!=admission.product_id:
    raise CatalogueConflict('Ordinary card checkpoint product differs from row identity')
   row=db.execute("""SELECT * FROM attempts
      WHERE product_id=? AND host=? AND url=? AND json_extract(payload,'$.card_operation.operation_id')=?
      ORDER BY id DESC LIMIT 1""",(product_id,host,url,operation_id)).fetchone()
   expected=dict(version=1,operation_id=operation_id,state='pending',
                 evidence=dict(job_id=owner,generation=admission.generation))
   if row is None or self._stored_attempt(row).get('card_operation')!=expected:
    raise CatalogueConflict('Ordinary card checkpoint reservation differs')
   return product_id
 def _card_head_matches(self, db, product_id, host, url, observation_id):
  """Check the exact canonical head using the caller's existing transaction."""
  return db.execute('SELECT 1 FROM heads WHERE product_id=? AND host=? AND url=? AND current_id=?',
                    (product_id, host, url, observation_id)).fetchone() is not None
 def check_selected_card_head(self, acquisition, *, owner, host, url, observation_id):
  """Fence a selected photo immediately before navigation under its live native owner."""
  with self._connection() as db:
   if not self._current_acquisition(db, acquisition, owner=owner):
    raise CatalogueConflict('Acquisition ownership lost before selected card transport')
   return self._card_head_matches(db, acquisition.product_id, host, url, observation_id)
 def record_card_capture(self,product_id,host,url,*,operation_id,reference,capability=None,acquisition=None,owner=None,request_sha256=None,archive_pending=False):
  """Append an input link under either explicit or ordinary acquisition authority.

  Exact private issuer/reference and ownership are rechecked under the write
  transaction; forged, duplicate or stale links raise before publication.
  Ordinary runner captures can announce an unconfirmed private archive attempt.
  """
  from .document_context import _validate_capture_link
  if type(archive_pending) is not bool or (archive_pending and acquisition is None):
   raise CatalogueConflict('Invalid capture archive authority')
  if acquisition is None:
   _validate_capture_link(capability,self,product_id,host,url,operation_id,reference)
  elif capability is not None or not isinstance(owner,str) or not owner:
   raise CatalogueConflict('Invalid acquisition capture authority')
  with self._connection(True)as db:
   if acquisition is None:
    _validate_capture_link(capability,self,product_id,host,url,operation_id,reference,connection=db)
   elif acquisition.product_id!=product_id or not self._current_acquisition(db,acquisition,owner=owner):
    raise CatalogueConflict('Acquisition ownership lost before capture link')
   states={}
   for row in db.execute('SELECT payload FROM attempts WHERE product_id=? AND host=? AND url=? ORDER BY id',(product_id,host,url)):
    item=self._decode(row['payload']).get('card_operation')
    if item:states[item['operation_id']]=item
   current=states.get(operation_id)
   if current is None or current['state']!='pending' or current['evidence'].get('captured_input'):raise CatalogueConflict('Capture input transition unavailable')
   if acquisition is not None and current['evidence']!=dict(job_id=owner,generation=acquisition.generation):
    raise CatalogueConflict('Capture input reservation differs')
   evidence=dict(current['evidence'],captured_input=reference)
   if acquisition is not None:
    _digest(request_sha256)
    evidence['request_sha256']=request_sha256
    if archive_pending:evidence['capture_archive']={'status':'pending'}
   value=dict(version=1,operation_id=operation_id,state='pending',evidence=evidence)
   payload=dict(outcome='unknown',reason='Native capture input retained; financial outcome pending',observation_id=None,source_url=None,card_operation=value)
   from .catalogue_observation_storage import validate_stored_attempt
   stamp=time.time()
   validate_stored_attempt(payload,dict(host=host,url=url,attempted_at=stamp))
   revision=self._revision(db)
   db.execute('INSERT INTO attempts(product_id,host,url,attempted_at,payload,revision) VALUES(?,?,?,?,?,?)',(product_id,host,url,stamp,_json(payload),revision))
 def record_card_archive(self,product_id,host,url,*,operation_id,reference,acquisition,owner,receipt):
  """Append the status of exactly one live, already-journaled capture after S3 returns."""
  from .acquisition_source_archive import valid_receipt
  if not valid_receipt(receipt) or receipt['status']=='pending':
   raise CatalogueConflict('Invalid capture archive receipt')
  with self._connection(True) as db:
   if acquisition.product_id!=product_id or not self._current_acquisition(db,acquisition,owner=owner):
    raise CatalogueConflict('Acquisition ownership lost before archive receipt')
   previous=db.execute(
    "SELECT * FROM attempts WHERE product_id=? AND host=? AND url=? AND json_extract(payload,'$.card_operation.operation_id')=? ORDER BY id DESC LIMIT 1",
    (product_id,host,url,operation_id)).fetchone()
   if previous is None:raise CatalogueConflict('Archive has no capture reservation')
   payload=self._decode(previous['payload'])
   operation=payload['card_operation'];evidence=operation['evidence']
   if (operation['state']!='pending' or evidence.get('job_id')!=owner
       or evidence.get('generation')!=acquisition.generation or evidence.get('captured_input')!=reference
       or evidence.get('capture_archive')!={'status':'pending'}):
    raise CatalogueConflict('Archive does not match pending capture')
   evidence['capture_archive']=receipt
   payload['reason']='Native capture archive status recorded'
   stamp=time.time()
   from .catalogue_observation_storage import validate_stored_attempt
   validate_stored_attempt(payload,dict(host=host,url=url,attempted_at=stamp))
   revision=self._revision(db)
   db.execute('INSERT INTO attempts(product_id,host,url,attempted_at,payload,revision) VALUES(?,?,?,?,?,?)',(product_id,host,url,stamp,_json(payload),revision))
 def pending_acquisition_input(self,acquisition,*,owner,host,url):
  """Read one unambiguous ordinary capture link without granting transport authority."""
  product_id=acquisition.product_id
  with self._connection() as db:
   if not self._current_acquisition(db,acquisition,owner=owner):
    raise CatalogueConflict('Acquisition ownership lost before capture read')
   states={}
   for row in db.execute("SELECT * FROM attempts WHERE product_id=? AND host=? AND url=? AND json_type(payload,'$.card_operation') IS NOT NULL ORDER BY id",(product_id,host,url)):
    item=self._stored_attempt(row).get('card_operation')
    if item is not None:states[item['operation_id']]=item
   pending=[item for item in states.values() if item['state']=='pending']
   if len(pending)!=1:return None
   item=pending[0];evidence=item['evidence']
   if (set(evidence)-{'capture_archive'}!={'job_id','generation','captured_input','request_sha256'}
       or type(evidence['generation']) is not int
       or not 0<evidence['generation']<=acquisition.generation):return None
   return item
 def publish_coverage(self,product_id,host,*,status,observed_at=None,reason='',product_presence='unknown',observation_id=None,diagnostics=None,acquisition=None,deferred_check=None):
  """Publish coverage under its lease and retain the prior empty search until new evidence."""
  if deferred_check is not None:deferred_check=safe_deferred_check(deferred_check,host)
  _host(host);_text(reason,2048,empty=True)
  if status not in {'unknown','deferred','error','review','found','no_match'} or product_presence not in {'unknown','observed'}:raise ValueError('Invalid coverage')
  if status not in {'unknown','deferred'}:_stamp(observed_at)
  elif observed_at is not None:_stamp(observed_at)
  if status=='found' and not observation_id:raise ValueError('Found coverage needs observation')
  if status=='no_match' and product_presence!='unknown':raise ValueError('No match does not prove absence')
  with self._connection(True) as db:
   if acquisition is not None and not self._admitted(db,acquisition,product_id):return False
   self._known(db,product_id)
   row = db.execute('SELECT host,payload FROM coverage WHERE product_id=? AND host=?',(product_id,host)).fetchone()
   if row is None:raise ValueError('Unconfigured coverage resource')
   current = self._coverage(row)
   if observation_id:
    observed=db.execute('SELECT * FROM observations WHERE id=? AND product_id=? AND host=?',(observation_id,product_id,host)).fetchone()
    if not observed:raise ValueError('Coverage observation missing')
    if observed_at!=observed['observed_at']:raise ValueError('Coverage date differs from source')
    if status=='found' and (product_presence!='observed' or self._observation(observed)['state']!='observed' or self._observation(observed)['raw_amount'] is None):raise ValueError('Found coverage must bind actual source facts')
    if status=='found' and not db.execute('SELECT 1 FROM heads WHERE product_id=? AND current_id=?',(product_id,observation_id)).fetchone():raise ValueError('Found coverage cannot restore historical observation')
   if current.get('observed_at') and (observed_at is None or observed_at<current['observed_at']):return False
   payload=dict(status=status,observed_at=observed_at,reason=reason,product_presence=product_presence,observation_id=observation_id,diagnostics=safe_diagnostics(diagnostics))
   if deferred_check is not None:payload['deferred_check']=deferred_check
   if status != 'no_match' and not observation_id:
    # A result without a completed search or bound observation leaves the
    # previous empty search as confirmed evidence for this product and host.
    previous_empty_search = (current['observed_at'] if current['status'] == 'no_match'
                             else current.get('prior_no_match_at'))
    if previous_empty_search is not None:
     payload['prior_no_match_at'] = _stamp(previous_empty_search)
   db.execute('UPDATE coverage SET payload=? WHERE product_id=? AND host=?',(_json(payload),product_id,host));self._revision(db);return True
 def _coverage(self,row):
  """Decode persisted coverage and validate the prior result on inconclusive rows."""
  payload=self._decode(row['payload'])
  if payload.get('deferred_check') is not None:
   try:safe_deferred_check(payload['deferred_check'],row['host'])
   except ValueError:raise CatalogueStoreError('Catalogue supplier deferral is corrupt') from None
  if 'prior_no_match_at' in payload:
   try:
    prior = _stamp(payload['prior_no_match_at'])
    observed = _stamp(payload.get('observed_at'))
    if (payload.get('status') not in ('unknown', 'deferred', 'review', 'error')
        or payload.get('observation_id') or prior > observed):
     raise ValueError('Invalid prior empty search')
   except (OverflowError, ValueError):
    raise CatalogueStoreError('Catalogue prior empty search is corrupt') from None
  return payload
 def _identity(self,raw,product_id):
  try:
   payload=self._decode(raw);identity=ProductIdentity(**{**payload,'features':tuple(tuple(v) for v in payload['features'])})
   if identity.key!=product_id:raise ValueError('Identity key mismatch')
   return identity.payload()
  except (KeyError,TypeError,ValueError,AttributeError) as error:raise CatalogueStoreError('Invalid catalogue identity') from error
 def _observation(self,row):
  try:
   from .catalogue_observation_storage import decode_stored_observation
   canonical=decode_stored_observation(self._decode(row['payload']))
   identity=canonical['identity'];identity=ProductIdentity(**{**identity,'features':tuple(tuple(v)for v in identity['features'])})
   canonical['identity']=identity.payload() # Existing typed view; identical stored JSON values.
   if canonical['observation_id']!=row['id'] or identity.key!=row['product_id'] or canonical['supplier_host']!=row['host'] or canonical['url']!=row['url'] or canonical['observed_at']!=row['observed_at']:raise ValueError('Stored source binding mismatch')
   return canonical
  except (KeyError,TypeError,ValueError,AttributeError) as error:raise CatalogueStoreError('Invalid catalogue observation') from error
 def _stored_attempt(self,row):
  """Read the existing journal and validate scheduled-refresh event bindings when present."""
  from .catalogue_observation_storage import validate_stored_attempt
  try:
   payload=self._decode(row['payload']);validate_stored_attempt(payload,row)
   if 'recorded_refresh' in payload:
    event = payload['recorded_refresh']
    if (type(event) is not dict or set(event) != {'version','state','operation_id','current_id'}
        or type(event['version']) is not int or event['version'] != 1
        or event['state'] not in {'pending','settled'}
        or any(type(event[key]) is not str or re.fullmatch(r'[a-f0-9]{32}',event[key]) is None
               for key in ('operation_id','current_id'))):
     raise ValueError('Invalid scheduled refresh event')
    if event['state'] == 'pending' and (payload['outcome'] != 'unknown' or payload['observation_id'] is not None
                                        or payload['source_url'] is not None):
     raise ValueError('Pending refresh cannot cite an observation')
    if payload['outcome'] == 'observed':
     if payload['observation_id'] != event['operation_id']:
      raise ValueError('Scheduled refresh observation binding differs')
     _url(payload['source_url'])
    elif payload['observation_id'] is not None or payload['source_url'] is not None:
     raise ValueError('Failed scheduled refresh cannot cite an observation')
   if 'supplier_timeout' in payload:
    from .failure_policy import validate_supplier_timeout_payload
    validate_supplier_timeout_payload(payload['supplier_timeout'], payload.get('recorded_refresh'),
                                      outcome=payload['outcome'], reason=payload['reason'])
   if 'capture_failure' in payload:
    from .failure_policy import validate_recorded_capture_failure
    event = payload.get('recorded_refresh')
    if event is None or event['state'] != 'settled':
     raise ValueError('Capture failure detail requires a settled refresh')
    validate_recorded_capture_failure(payload['capture_failure'], operation_id=event['operation_id'],
                                      outcome=payload['outcome'], reason=payload['reason'])
   return {**dict(host=row['host'],url=row['url'],attempted_at=row['attempted_at'],**payload),'catalogue_attempt_id':row['id'],'catalogue_attempt_revision':row['revision']}
  except (KeyError,TypeError,ValueError,AttributeError)as error:raise CatalogueStoreError('Invalid catalogue attempt journal')from error

 def _refresh_attempts(self, db, product_id: str, *, include_history: bool):
  """Show one effective scheduled attempt in ordinary reports and both events in audits."""
  rows = db.execute('SELECT * FROM attempts WHERE product_id=? ORDER BY attempted_at,id', (product_id,))
  attempts = [self._stored_attempt(row) for row in rows]
  if include_history:
   return attempts
  settled = {
   (attempt['host'], attempt['url'], event['operation_id'])
   for attempt in attempts if (event := attempt.get('recorded_refresh')) and event['state'] == 'settled'
  }
  return [
   attempt for attempt in attempts
   if not (event := attempt.get('recorded_refresh')) or event['state'] != 'pending'
   or (attempt['host'], attempt['url'], event['operation_id']) not in settled
  ]
 def resolve_observation(self,product_id,observation_id):
  """Resolve trusted stored facts, not a client-supplied payload, in one revision."""
  with self._connection() as db:
   product=db.execute('SELECT identity FROM products WHERE id=?',(product_id,)).fetchone()
   if not product:return None
   row=db.execute('SELECT * FROM observations WHERE product_id=? AND id=?',(product_id,observation_id)).fetchone()
   if not row:return None
   return dict(revision=db.execute('SELECT revision FROM meta WHERE id=1').fetchone()[0],product_id=product_id,identity=self._identity(product['identity'],product_id),observation=self._observation(row),current=bool(db.execute('SELECT 1 FROM heads WHERE product_id=? AND current_id=?',(product_id,observation_id)).fetchone()))
 def read_coverage(self,product_id,host,*,acquisition=None,owner=None):
  """One fresh configured host, without unrelated heads/history/host decoding."""
  host=_host(host)
  if owner is not None:_text(owner,256)
  with self._connection() as db:
   product=db.execute('SELECT identity FROM products WHERE id=?',(product_id,)).fetchone()
   if not product:raise CatalogueConflict('Unknown catalogue product')
   self._identity(product['identity'],product_id)
   if acquisition is not None and (acquisition.product_id!=product_id or self._current_acquisition(db,acquisition,owner=owner) is None):raise CatalogueConflict('Acquisition ownership lost')
   row=db.execute('SELECT * FROM coverage WHERE product_id=? AND host=?',(product_id,host)).fetchone()
   if row is None:raise CatalogueConflict('Unconfigured coverage resource')
   payload=self._coverage(row)
   if payload.get('observation_id'):
    observation=db.execute('SELECT * FROM observations WHERE product_id=? AND host=? AND id=?',(product_id,host,payload['observation_id'])).fetchone()
    if not observation:raise CatalogueStoreError('Invalid coverage observation')
    actual=self._observation(observation)
    if payload.get('observed_at')!=actual['observed_at']:raise CatalogueStoreError('Invalid coverage observation date')
    if payload.get('status')=='found' and not db.execute('SELECT 1 FROM heads WHERE product_id=? AND host=? AND current_id=?',(product_id,host,payload['observation_id'])).fetchone():raise CatalogueStoreError('Invalid current coverage observation')
   return payload
 def lookup(self,identity,*,include_history=False):
  return self.read_snapshot([identity],include_history=include_history)['products'][identity.key]
 def _recovery_source_evidence(self,db):
  from .acquisition_source_intent import digest
  observations=[tuple(row) for row in db.execute('SELECT * FROM observations ORDER BY id')]
  heads=[tuple(row) for row in db.execute('SELECT * FROM heads ORDER BY product_id,host,url')]
  return dict(observations_sha256=digest(observations),observation_count=len(observations),heads_sha256=digest(heads))
 def _recovery_source_guard(self,db,expected):
  if expected is not None and self._recovery_source_evidence(db)!=expected:raise CatalogueConflict('Startup source evidence changed')
 def recovery_source_evidence(self):
  """Exact immutable SQL source inventory for explicit startup adoption only."""
  with self._connection() as db:return self._recovery_source_evidence(db)

 def all_snapshot(self,*,include_history=False):
  """Managed background inventory; current canonical products in one revision."""
  return self.read_snapshot(None,include_history=include_history)
 def first_recorded_product(self) -> dict | None:
  """Read the identity and one validated head in stable primary-key order."""
  with self._connection() as db:
   head = db.execute('SELECT * FROM heads ORDER BY product_id,host,url LIMIT 1').fetchone()
   return self._recorded_product_from_head(db, head) if head is not None else None

 def current_recorded_product(self, product_id: str, observation_id: str) -> dict | None:
  """Resolve only the pinned current head; historical or absent observations select nothing."""
  _digest(product_id)
  if type(observation_id) is not str or not re.fullmatch(r'[a-f0-9]{32}', observation_id):
   raise ValueError('Invalid recorded observation identity')
  with self._connection() as db:
   heads = db.execute('SELECT * FROM heads WHERE product_id=? AND current_id=? LIMIT 2',
                      (product_id, observation_id)).fetchall()
   if len(heads) > 1:
    raise CatalogueStoreError('Recorded observation belongs to multiple heads')
   return self._recorded_product_from_head(db, heads[0]) if heads else None

 def _recorded_product_from_head(self, db, head) -> dict:
  """Read and validate the selected head and last-good observation in the same snapshot."""
  product = db.execute('SELECT identity FROM products WHERE id=?',(head['product_id'],)).fetchone()
  if product is None:
   raise CatalogueStoreError('Broken catalogue head')
  rows = db.execute('SELECT * FROM observations WHERE product_id=? AND id IN (?,?)',
                    (head['product_id'], head['current_id'], head['last_good_id']))
  observations = {row['id']:self._observation(row) for row in rows}
  return dict(product_id=head['product_id'], identity=self._identity(product['identity'],head['product_id']),
              heads=self._snapshot_heads([head],observations))

 def _snapshot_heads(self, head_rows, observations) -> list[dict]:
  """Resolve and validate current and last-good references from one catalogue read."""
  heads = []
  for row in head_rows:
   current = observations.get(row['current_id'])
   last_good = observations.get(row['last_good_id'])
   if current is None or (row['last_good_id'] and last_good is None):
    raise CatalogueStoreError('Broken catalogue head')
   for observation in (current,last_good):
    if observation is not None and (observation['supplier_host'],observation['url']) != (row['host'],row['url']):
     raise CatalogueStoreError('Catalogue head source binding changed')
   heads.append(dict(host=row['host'],url=row['url'],current=current,last_good=last_good))
  return heads

 def read_snapshot(self, identities: Iterable[ProductIdentity] | None = None, *, include_history: bool = False) -> dict:
  """One revision of current heads/last-good; full history is explicit audit only."""
  if type(include_history) is not bool:raise ValueError('Invalid history mode')
  with self._connection() as db:
   return self._read_snapshot(db,identities,include_history=include_history)

 def _read_snapshot(self, db: sqlite3.Connection, identities: Iterable[ProductIdentity] | None,
                    *, include_history: bool) -> dict:
  """Assemble catalogue data inside the snapshot already opened by the caller."""
  result={}
  revision=db.execute('SELECT revision FROM meta WHERE id=1').fetchone()[0]
  inventory=identities is None
  if identities is None:identities=[ProductIdentity(**self._identity(r['identity'],r['id'])) for r in db.execute('SELECT id,identity FROM products ORDER BY id')]
  for identity in identities:
   key=identity.key
   candidates=([db.execute('SELECT * FROM products WHERE id=?',(key,)).fetchone()] if inventory else self._identity_candidates(db,identity))
   if len(candidates)>1:
    result[key]=self._ambiguous_identity(db,identity,candidates,revision);continue
   product=candidates[0] if candidates else None
   if product is None:result[key]=None;continue
   product_id=product['id']
   head_rows=list(db.execute('SELECT * FROM heads WHERE product_id=?',(product_id,)))
   if include_history:
    observations={r['id']:self._observation(r) for r in db.execute('SELECT * FROM observations WHERE product_id=? ORDER BY revision',(product_id,))}
   else:
    ids=sorted({r[field] for r in head_rows for field in ('current_id','last_good_id') if r[field]})
    observations={}
    for offset in range(0,len(ids),400):
     chunk=ids[offset:offset+400];marks=','.join('?' for _ in chunk)
     observations.update({r['id']:self._observation(r) for r in db.execute(f'SELECT * FROM observations WHERE product_id=? AND id IN ({marks})',(product_id,*chunk))})
   heads=self._snapshot_heads(head_rows,observations)
   allocation=db.execute('SELECT * FROM acquisitions WHERE product_id=?',(product_id,)).fetchone()
   acquisition={k:allocation[k] for k in ('status','error','generation','lease_until')} if allocation else None
   completion=self._completion(db,product_id,allocation)
   result[key]=dict(
       product_id=product_id, identity=self._identity(product['identity'],product_id),
       created_at=product['created_at'], known=True, revision=revision, heads=heads,
       history=list(observations.values()) if include_history else [], history_included=include_history,
       coverage={row['host']:self._coverage(row) for row in
                 db.execute('SELECT * FROM coverage WHERE product_id=?',(product_id,))},
       refresh_attempts=self._refresh_attempts(db,product_id,include_history=include_history),
       acquisition=dict(acquisition) if acquisition else None,
       acquisition_owner=allocation['owner'] if allocation else None, acquisition_completion=completion,
   )
  return dict(revision=revision,products=result)

 def scheduled_refresh_selection(self) -> ScheduledRefreshSelection:
  """Freeze eligible heads in dispatch order and count overdue heads still in retry delay."""
  with self._connection() as db:
   now = time.time()
   timing = {
       (row['product_id'], row['host'], row['url']): (row['attempted_at'], row['confirmed_at'])
       for row in db.execute('SELECT product_id,host,url,attempted_at,confirmed_at '
                             'FROM scheduled_refresh_freshness JOIN heads USING(product_id,host,url)')
   }
   products = self._read_snapshot(db, None, include_history=False)['products']

  cards: list[tuple[tuple[bool, float, RefreshCardKey], tuple[dict, dict]]] = []
  retry_deferred = 0
  for product in products.values():
   for head in product['heads']:
    key = (product['product_id'], head['host'], head['url'])
    attempted_at, confirmed_at = timing.get(key, (0.0, None))
    if confirmed_at is not None and confirmed_at > now - _SCHEDULED_FRESHNESS_SECONDS:
     continue
    retry = attempted_at > (confirmed_at or 0)
    if retry and attempted_at > now - _SCHEDULED_RETRY_SECONDS:
     retry_deferred += 1
     continue
    # A retry cannot continually displace due cards. Among retries, the card
    # least recently attempted leads even if several keep failing across slots.
    priority = (retry, attempted_at if retry else (confirmed_at or 0.0), key)
    cards.append((priority, (product, head)))
  cards.sort()  # Each priority ends with the unique native card key.
  return ScheduledRefreshSelection(tuple(card for _, card in cards), retry_deferred)


def require_catalogue_completion(snapshot,positions,known,*,configured_hosts,primary_hosts,components_sha256,runtime_sha256):
 """Final-only guard on a trusted frozen server snapshot, never client metadata."""
 from ..equipment_output_policy import is_graftio_equipment
 from .acquisition_frontier import validate_completion_receipt,CompletionUnknown
 missing=[]
 for index in known:
  position=positions[index]
  if getattr(position,'is_unique',False) or is_graftio_equipment(position):continue
  identity=identity_for_position(position);product=snapshot.get('products',{}).get(identity.key)
  receipt=product.get('acquisition_completion') if product else None
  try:
   if not receipt:raise CompletionUnknown('completion_unknown')
   value=validate_completion_receipt(receipt);allocation=product.get('acquisition') or {}
   from .product_identity import alternative_policy
   if value.get('alternatives_policy_sha256','')!=alternative_policy(position)['sha256']:raise CompletionUnknown('completion_policy_changed')
   if (allocation.get('status')!='done' or allocation.get('error') or allocation.get('generation')!=value['generation']
       or product['product_id']!=value['product_id'] or identity.key!=value['requested_identity_sha256']
       or value['configured_hosts']!=list(configured_hosts) or value['primary_hosts']!=list(primary_hosts)
       or value['components_sha256']!=components_sha256
       or value['runtime_sha256']!=(runtime_sha256(value) if callable(runtime_sha256) else runtime_sha256)):raise CompletionUnknown('completion_binding_changed')
  except (CompletionUnknown,KeyError,TypeError,ValueError) as error:
   missing.append(str(getattr(position,'number',index))+': '+str(error))
 if missing:raise CatalogueConflict('catalogue_completion_required: '+'; '.join(missing))


from .failure_policy import ResearchControlError

class RetainedCardUncertain(ResearchControlError):
 def __init__(self):super().__init__('Предыдущая операция этой карточки имеет неопределённый исход; автоматический повтор не выполнен')

def provider_attempts(events):
 from ..research_publication import valid_label
 output=[]
 for event in events:
  if event.get('stage')!='provider_transport':continue
  label=event.get('label')
  if not valid_label('provider_transport',label):return None
  output.append(json.loads(label))
 return output

def definitely_presend(events):
 """Require complete before-send evidence; a recorded navigation leaves the card outcome uncertain."""
 if type(events) is not list or not 0<len(events)<1024:return False
 if len(json.dumps([v for v in events if v.get('stage')=='provider_transport']).encode())>6000:return False
 if any(v.get('stage') in {'telemetry_rejected','navigation'} or v.get('omitted_fields') for v in events):return False
 attempts=provider_attempts(events)
 return bool(attempts) and all(v['outcome']=='error' and v['proven_presend'] is True and v['endpoint_send_started'] is False for v in attempts)

def _replay_digest(value):return hashlib.sha256(json.dumps(value,ensure_ascii=False,separators=(',',':'),sort_keys=True).encode()).hexdigest()

def _terminal(research,job,header,receipts):
 if header.get('status') in {'done','error','cancelled'}:return
 receipt=(receipts or {}).get(job)
 if type(receipt) is not dict:raise ValueError('Retained running job requires verified terminal receipts')
 values=[]
 for role in ('parent','child'):
  path=Path(receipt[role+'_path'])
  if path.is_symlink() or path.stat().st_size>1024*1024:raise ValueError('Unsafe terminal receipt')
  raw=path.read_bytes()
  if hashlib.sha256(raw).hexdigest()!=receipt[role+'_sha256']:raise ValueError('Terminal receipt changed')
  values.append(json.loads(raw))
 parent,child=values
 if parent.get('child_reaped') is not True or parent.get('cleanup_verified') is not True or child.get('job_id')!=job:raise ValueError('Retained job termination unverified')

def import_retained_uncertainty(catalogue,research,*,job_ids,terminal_receipts=None):
 """Use only an owned verified seed copy. Never query an old live/original store.

 Frontier/response/outcome hashes bind card identity; provider batch IDs are kept
 separate from card operation IDs. A reason string alone cannot create a barrier.
 """
 from ..schemas import PositionIn
 from ..research_store import ACQUISITION_FRONTIER_KEY
 from .acquisition_frontier import validate_frontier,NeutralRecords,FrontierController
 from .catalogue import identity_for_position
 report=[]
 with research.lock:
  for job in job_ids:
   header=research.materialize(job,include_events=False)['job'];_terminal(research,job,header,terminal_receipts)
   inputs,input_sha=research._acquisition_input(job)
   positions=[PositionIn.model_validate(v) for v in inputs['positions']]
   for row in research.db.execute('SELECT idx,payload FROM rows WHERE job=? ORDER BY idx',(job,)):
    idx=row['idx'];raw_frontier=json.loads(row['payload']).get(ACQUISITION_FRONTIER_KEY)
    if raw_frontier is None:continue
    frontier=validate_frontier(raw_frontier,job_id=job,input_sha256=input_sha,positions=positions,configured_hosts=inputs['configured_hosts'],index=idx)
    product_id=identity_for_position(positions[idx]).key
    if product_id!=frontier['product_id']:raise ValueError('Retained product identity differs')
    product=catalogue.lookup(identity_for_position(positions[idx]))
    if product is None:raise ValueError('Retained catalogue product missing')
    records=NeutralRecords(research.root/'acquisition'/job/product_id,frontier)
    controller=FrontierController(frontier,records)
    candidates=[]
    for query in frontier['queries']:
     card=query.get('current_card')
     if card is not None:
      native=controller.candidate(query['id'],card.get('index',query['cursor']))
      if native['url']!=card['url'] or native['host']!=card['host']:raise ValueError('Retained current card changed')
      candidates.append((card,dict(basis='terminal_current_card',frontier_sha256=_replay_digest(frontier))))
    for card in controller.completed_cards():
     if card['outcome'] is None:continue
     outcome=records._read(card['outcome'])
     if outcome.get('operation_id')!=card['operation_id'] or outcome.get('url')!=card['url'] or outcome.get('host')!=card['host']:raise ValueError('Retained outcome binding differs')
     completion=outcome.get('completion',{});code=completion.get('evidence',{}).get('code')
     if completion.get('disposition')!='uncertain' or code not in {'llm_operation_failed','card_operation_budget'}:continue
     # A previous row's transport batch is not a card binding. Preserve the
     # native operation's actual unknown outcome; never infer post-send here.
     evidence=dict(basis='retained_card_outcome_unknown',submission_stage='unknown',frontier_sha256=_replay_digest(frontier),outcome_sha256=card['outcome']['sha256'],uncertainty_code=code)
     candidates.append((card,evidence))
    for card,evidence in candidates:
     committed=catalogue.resolve_observation(product_id,card['operation_id'])
     if committed is not None:
      actual=committed['observation']
      if actual['requested_url']!=card['url'] or actual['supplier_host']!=card['host']:raise ValueError('Retained committed binding differs')
      report.append(dict(product_id=product_id,operation_id=card['operation_id'],state='already_observed'));continue
     evidence.update(source_job=job,source_index=idx)
     answer=catalogue.card_operation(product_id,card['host'],card['url'],operation_id=card['operation_id'],evidence=evidence)
     report.append(dict(product_id=product_id,url=card['url'],operation_id=card['operation_id'],state='imported' if answer['allowed'] else 'already_pending',evidence=evidence))
 return report
