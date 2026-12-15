"""Versioned remote research boundary; no business authority or Settings imports.

Closed parse/research/known-card/build and candidate approval commands share one
durable dispatch. Control never owns a native catalogue; capture/base commands
remain unavailable. Approval recovery reads only committed native receipts.
Published values are immutable runner snapshots, never freshly checked prices.
"""
import hashlib,json,re
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import NotRequired, TypedDict, cast
from urllib.parse import urlsplit
CATALOGUE_ADMISSION_REPORT='catalogue_admission_snapshot_changed'
SUPPLIER_HOLD_REPORT='supplier_checks_deferred'
MODEL_STOP_REPORT='llm_unavailable'
CATALOGUE_PRICE_REFRESH = 'catalogue_price_refresh'
CATALOGUE_REFRESH_ACTOR = 'service:catalogue-price-refresh'
SUPPLIER_HOLD_REASON='Проверки поставщиков отложены; показаны сохранённые результаты'
MAX_JSON=16*1024*1024
MAX_ARTIFACT=64*1024*1024
MAX_TOTAL=256*1024*1024
MAX_MEMBERS=128
ORDINARY_CARD_CHECKPOINTS = 'ordinary_card_checkpoints'
class ProtocolError(ValueError):pass


def report_card_url(url: str, host: str) -> str | None:
 """Disclose an exact public card URL only when it carries no credentials or query."""
 if type(url) is not str or len(url)>2048 or re.search(r'[\\\x00-\x20\x7f?#]',url):
  return None
 try:
  parts=urlsplit(url)
  name=(parts.hostname or '').removeprefix('www.')
  if (parts.scheme not in {'http','https'} or parts.username is not None or parts.password is not None
      or parts.port not in (None,80 if parts.scheme=='http' else 443)
      or not (name==host or name.endswith('.'+host))):
   return None
 except ValueError:
  return None
 return url


def _ordinary_market_position(position: dict) -> bool:
 """Apply the shared own-equipment rule to the sealed row's display and source evidence."""
 from .equipment_output_policy import is_graftio_equipment

 name=position.get('name')
 type_mark=position.get('type_mark','')
 if position.get('is_unique',False) is not False or type(name) is not str or type(type_mark) is not str:
  return False
 return not is_graftio_equipment(SimpleNamespace(
  number=position['number'], name=name, type_mark=type_mark, source_evidence=position.get('source_evidence')))


def ordinary_card_checkpoints(snapshot: dict, envelope: dict, fence: int, *, previous: dict | None = None) -> list[dict]:
 """Validate same-fence reservations and keep any retained operation's selector immutable."""
 if ORDINARY_CARD_CHECKPOINTS not in snapshot:
  return []
 records=snapshot[ORDINARY_CARD_CHECKPOINTS]
 if (envelope['kind']!='research' or envelope['payload'].get('acquisition_mode')!='missing_data'
     or type(records) is not list):
  raise ProtocolError('runner_card_checkpoint_invalid')
 positions=envelope['payload'].get('positions')
 rows=snapshot.get('rows')
 hosts=snapshot.get('configured_hosts')
 if (type(positions) is not list or type(rows) is not list or type(hosts) is not list
     or type(fence) is not int or fence<=0):
  raise ProtocolError('runner_card_checkpoint_invalid')
 seen_operations=set()
 seen_selectors=set()
 checked_rows=set()
 prior={item['operation_id']:item for item in ordinary_card_checkpoints(previous,envelope,fence)} if previous else {}
 for record in records:
  if type(record) is not dict or set(record)!={
      'version','job_id','fence','position_index','position_number','generation',
      'product_id','operation_id','host','url','url_sha256'}:
   raise ProtocolError('runner_card_checkpoint_invalid')
  index=record['position_index']
  host=record['host']
  if (type(record['version']) is not int or record['version']!=1
      or record['job_id']!=snapshot.get('job_id') or type(record['fence']) is not int or record['fence']!=fence
      or type(index) is not int or not 0<=index<len(positions) or type(positions[index]) is not dict
      or type(positions[index].get('number')) is not int
      or type(record['position_number']) is not int or record['position_number']!=positions[index].get('number')
      or type(record['generation']) is not int or record['generation']<=0
      or type(host) is not str or host not in hosts or not re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}',host)
      or any(type(record[key]) is not str or not re.fullmatch(r'[a-f0-9]{'+str(size)+r'}',record[key])
             for key,size in (('product_id',64),('operation_id',32),('url_sha256',64)))):
   raise ProtocolError('runner_card_checkpoint_invalid')
  url=record['url']
  row=rows[index] if index<len(rows) else None
  selector=(record['product_id'],host,record['url_sha256'])
  if (record['operation_id'] in seen_operations or selector in seen_selectors
      or (record['operation_id'] in prior and prior[record['operation_id']]!=record)
      or type(row) is not dict or type(row.get('index')) is not int or row['index']!=index
      or type(row.get('number')) is not int or row['number']!=record['position_number']
      or row.get('catalogue_product_id')!=record['product_id']
      or (url is not None and (type(url) is not str or report_card_url(url,host)!=url
          or hashlib.sha256(url.encode()).hexdigest()!=record['url_sha256']))):
   raise ProtocolError('runner_card_checkpoint_invalid')
  if index not in checked_rows:
   if not _ordinary_market_position(positions[index]):
    raise ProtocolError('runner_card_checkpoint_invalid')
   checked_rows.add(index)
  seen_operations.add(record['operation_id'])
  seen_selectors.add(selector)
 return records


def model_stop_report_reason(snapshot: dict) -> str | None:
 """Recognize an uncancelled global model stop from its saved typed diagnostic."""
 stop=snapshot.get('first_stop')
 if (snapshot.get('status')!='error' or snapshot.get('cancel_requested')
     or type(stop) is not dict or stop.get('failure_source')!='llm'
     or stop.get('failure_scope')!='global'):
  return None
 code=stop.get('code')
 status=stop.get('http_status')
 account_refusal=(type(status) is int and stop.get('failure_cause')==code
                  and (code=='llm_auth_error' and status in (401,403)
                       or code=='llm_insufficient_balance' and status==402))
 if code!=MODEL_STOP_REPORT and not account_refusal:
  return None
 reason=stop.get('reason')
 return reason if isinstance(reason,str) and reason.strip() else 'API модели недоступен'


def catalogue_admission_stop_valid(stop: object, job: str) -> bool:
 """Recognize a cleaned, same-job refusal for both revision-guarded attempts."""
 if type(stop) is not dict or set(stop) != {
     'code','job_id','position_index','position_number','expected_revision',
     'retry_expected_revision','prior_generation','cleanup_confirmed',
 }:
  return False
 first, retry = stop['expected_revision'], stop['retry_expected_revision']
 generation = stop['prior_generation']
 return (stop['code']=='snapshot_changed' and stop['job_id']==job
         and stop['cleanup_confirmed'] is True
         and type(stop['position_index']) is int and stop['position_index']>=0
         and type(stop['position_number']) is int
         and type(first) is int and type(retry) is int and 0<=first<retry
         and (generation is None or type(generation) is int and generation>0))

def supplier_hold_report_valid(snapshot: object, job: str) -> bool:
 """Recognize only a native supplier hold closed after confirmed catalogue cleanup."""
 if type(snapshot) is not dict:
  return False
 stop=snapshot.get('supplier_hold_stop')
 return (snapshot.get('job_id')==job and snapshot.get('status')=='error'
         and snapshot.get('error_code')==SUPPLIER_HOLD_REPORT
         and snapshot.get('acquisition_mode')=='missing_data'
         and not any(snapshot.get(key) for key in ('cancel_requested','first_stop','awaiting_supplier',
                                                   'awaiting_provider','awaiting_slice','catalogue_awaiting_products'))
         and type(stop) is dict and set(stop)=={'job_id','cleanup_confirmed'}
         and stop['job_id']==job and stop['cleanup_confirmed'] is True)

def canonical(value):
 try:return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
 except (ValueError,TypeError):raise ProtocolError('runner_json_invalid')from None

def digest(value):return hashlib.sha256(canonical(value)).hexdigest()
def identifier(value):
 if type(value)is not str or not re.fullmatch('[a-f0-9]{12}',value):raise ProtocolError('runner_job_invalid')
 return value

def bounded(value):
 raw=canonical(value)
 if len(raw)>MAX_JSON:raise ProtocolError('runner_json_too_large')
 return json.loads(raw)

def manifest(value):
 if type(value)is not list or len(value)>MAX_MEMBERS:raise ProtocolError('runner_manifest_invalid')
 names=set();total=0
 for entry in value:
  if type(entry)is not dict or set(entry)!={'name','sha256','bytes','content_type'}:raise ProtocolError('runner_manifest_invalid')
  name=entry['name']
  if type(name)is not str or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]{0,127}',name)or name in names or '..'in name:raise ProtocolError('runner_artifact_name_invalid')
  names.add(name)
  if type(entry['sha256'])is not str or not re.fullmatch('[a-f0-9]{64}',entry['sha256']):raise ProtocolError('runner_artifact_hash_invalid')
  if type(entry['bytes'])is not int or not 0<=entry['bytes']<=MAX_ARTIFACT:raise ProtocolError('runner_artifact_size_invalid')
  if entry['content_type']not in {'application/json','application/zip','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','image/png','image/jpeg','application/pdf'}:raise ProtocolError('runner_artifact_type_invalid')
  total+=entry['bytes']
 if total>MAX_TOTAL:raise ProtocolError('runner_artifacts_too_large')
 return bounded(value)

def has_refresh_progress(snapshot: object) -> bool:
 """Detect fields reserved for terminal scheduled-refresh publication."""
 return type(snapshot) is dict and (
     'refresh_progress' in snapshot or snapshot.get('error_code')=='runner_price_refresh_work_budget')


def _validate_refresh_progress(snapshot: dict) -> None:
 """Validate old scheduled receipts and require partial status for overdue retry deferrals."""
 progress = snapshot['refresh_progress']
 counts = {'planned','checked','changed','unchanged','comparison_unknown','skipped','interrupted','not_reached'}
 observed, recorded = snapshot.get('observed_cards'), snapshot.get('recorded_cards')
 if (type(progress) is not dict or not counts <= progress.keys() <= counts | {'retry_deferred'}
     or any(type(value) is not int or value < 0 for value in progress.values())
     or (progress.get('retry_deferred', 0) > 0 and snapshot.get('partial') is not True)
     or type(observed) is not int or type(recorded) is not int
     or progress['planned']!=sum(progress[key] for key in ('checked','skipped','interrupted','not_reached'))
     or recorded!=progress['checked']+progress['skipped']
     or observed!=sum(progress[key] for key in ('changed','unchanged','comparison_unknown'))
     or observed>progress['checked']):
  raise ProtocolError('runner_refresh_progress_invalid')


def public_snapshot(value,job_id,entries=()):
 """Validate job-bound result data and resolve only previously registered artifacts."""
 value=bounded(value)
 if type(value)is not dict or value.get('job_id')!=job_id:raise ProtocolError('runner_snapshot_invalid')
 if has_refresh_progress(value):
  if 'refresh_progress' not in value:raise ProtocolError('runner_refresh_progress_invalid')
  _validate_refresh_progress(value)
 # Client-facing cache locators can ONLY resolve registered immutable bytes.
 by_name={e['name']:e for e in entries}
 def walk(item):
  """Replace client-facing cache paths with registered immutable artifact URLs."""
  if isinstance(item,dict):
   for key,child in list(item.items()):
    if key in {'screenshot_path','screenshot_url','context_capture_path','context_capture_url','screenshot_product','screenshot_context','screenshot_requisites'}and isinstance(child,str):
     name=PurePosixPath(child.replace('\\','/')).name
     item[key]=f'/runner-results/{job_id}/{by_name[name]["sha256"]}'if name in by_name else ''
    else:walk(child)
  elif isinstance(item,list):
   for child in item:walk(child)
 walk(value)
 value['runner_snapshot']=True
 value['runner_snapshot_current_validation']=False
 return value


# Closed commands; upload names are display metadata, never server paths.
INPUT_SUFFIXES={'.pdf','.docx','.xlsx','.xlsm','.xls','.png','.jpg','.jpeg','.tif','.tiff'}
class PriceRefreshTarget(TypedDict):
 """Exact current native observation authorized for one private price canary."""

 product_id: str
 starting_observation_id: str


def price_refresh_target(value: object) -> PriceRefreshTarget:
 """Accept a closed pair of opaque native identifiers without a supplier URL."""
 if (type(value) is not dict or set(value) != {'product_id', 'starting_observation_id'}
     or type(value['product_id']) is not str or re.fullmatch('[a-f0-9]{64}', value['product_id']) is None
     or type(value['starting_observation_id']) is not str
     or re.fullmatch('[a-f0-9]{32}', value['starting_observation_id']) is None):
  raise ProtocolError('runner_price_refresh_payload_invalid')
 return cast(PriceRefreshTarget, value)


SELECTED_CARD_PHOTO = 'selected_card_photo'


def selected_card_photo_payload(value: object, *, sealed: bool = False) -> dict:
 """Validate one canonical HTTPS card and its immutable catalogue selection."""
 fields = {'positions', 'url', 'product_id', 'observation_id', 'expected_revision'}
 if type(value) is not dict or (set(value) != fields and (not sealed or set(value) != fields | {'authorization'})):
  raise ProtocolError('runner_selected_card_photo_invalid')
 url = value['url']
 known_cards_payload({'positions': value['positions'], 'targets': [{'index': 0, 'url': url}], 'extract': False})
 parts = urlsplit(url)
 if (not parts.path or parts.netloc != parts.hostname
     or type(value['product_id']) is not str or re.fullmatch('[a-f0-9]{64}', value['product_id']) is None
     or type(value['observation_id']) is not str or re.fullmatch('[a-f0-9]{32}', value['observation_id']) is None
     or type(value['expected_revision']) is not int or not 1 <= value['expected_revision'] < 2**63):
  raise ProtocolError('runner_selected_card_photo_invalid')
 if 'authorization' in value:
  from .search.known_capture_intent import KnownCaptureRefused, validate_point_authority
  try:
   validate_point_authority(value)
  except KnownCaptureRefused as error:
   raise ProtocolError('runner_selected_card_photo_authority_invalid') from error
 return value


def command(value: object) -> dict:
 """Validate and return a bounded closed dispatch envelope without side effects.

 Legacy research input is wrapped as version1. Known-card targets are checked
 here before queue persistence; full native positions are validated by the
 executor. ProtocolError means refusal, never an empty/successful command.
 The service price command accepts an exclusive scheduled or one-card mode.
 """
 value=bounded(value)
 if type(value)is not dict:raise ProtocolError('runner_command_invalid')
 if 'version'not in value:
  if set(value)!={'positions','acquisition_mode'}:raise ProtocolError('runner_command_invalid')
  return {'version':1,'kind':'research','payload':value}
 supported_kinds = {
  'parse', 'research', 'known_cards', 'known_cards_new_capture', 'build', SELECTED_CARD_PHOTO, 'ordinary_card_reconciliation',
  'candidate_review', 'candidate_confirm', 'candidate_revoke', CATALOGUE_PRICE_REFRESH,
 }
 if (
  set(value) != {'version', 'kind', 'payload'}
  or type(value['version']) is not int
  or value['version'] != 1
  or value['kind'] not in supported_kinds
  or type(value['payload']) is not dict
 ):
  raise ProtocolError('runner_command_invalid')
 if value['kind'] == CATALOGUE_PRICE_REFRESH:
  payload = value['payload']
  if set(payload)=={'scheduled'}:
   if payload['scheduled'] is not True:
    raise ProtocolError('runner_price_refresh_payload_invalid')
  elif payload:
   if set(payload) not in ({'canary'}, {'canary', 'target'}, {'canary', 'target', 'network_diagnostic'}) or payload['canary'] is not True:
    raise ProtocolError('runner_price_refresh_payload_invalid')
   if 'target' in payload:
    price_refresh_target(payload['target'])
   if 'network_diagnostic' in payload and payload['network_diagnostic'] is not True:
    raise ProtocolError('runner_price_refresh_payload_invalid')
 if value['kind'] == 'known_cards':
  known_cards_payload(value['payload'])
 if value['kind'] == 'known_cards_new_capture':
  new_capture_payload(value['payload'])
 if value['kind'] == 'ordinary_card_reconciliation':
  from .ordinary_card_reconciliation import validate_selection
  validate_selection(value['payload'])
 if value['kind'] == SELECTED_CARD_PHOTO:
  selected_card_photo_payload(value['payload'],sealed=True)
 if value['kind'].startswith('candidate_'):
  payload=value['payload'];kind=value['kind']
  fields={'approval_id','expected_revision','reason'}if kind=='candidate_revoke'else{'position','catalogue_ref'}
  if kind=='candidate_confirm':fields|={'expected_material_sha256','confirmed_product_title','confirmed_article','confirmed_raw_amount','confirmed_sale_unit','requested_unit','units_per_sale_unit','reason'}
  if set(payload)!=fields:raise ProtocolError('runner_approval_payload_invalid')
  if kind!='candidate_revoke'and(type(payload['position'])is not dict or type(payload['catalogue_ref'])is not dict or set(payload['catalogue_ref'])!={'product_id','observation_id'}):raise ProtocolError('runner_approval_source_invalid')
 if value['kind']=='research' and set(value['payload'])!={'positions','acquisition_mode'}:raise ProtocolError('runner_research_invalid')
 if value['kind']=='parse':
  q=value['payload']
  if set(q)!={'object_name','discipline','unique_names','sources'}or any(type(q[k])is not str for k in ('object_name','discipline','unique_names')):raise ProtocolError('runner_parse_invalid')
  sources=q['sources']
  if type(sources)is not list or not 1<=len(sources)<=20:raise ProtocolError('runner_inputs_invalid')
  seen=set();total=0
  for x in sources:
   if type(x)is not dict or set(x)!={'kind','index','filename','suffix','sha256','bytes'}:raise ProtocolError('runner_input_invalid')
   if x['kind']not in {'spec','letter'}or type(x['index'])is not int or not 0<=x['index']<20 or (x['kind'],x['index'])in seen:raise ProtocolError('runner_input_index_invalid')
   seen.add((x['kind'],x['index']))
   if type(x['filename'])is not str or len(x['filename'])>255 or any(ord(c)<32 for c in x['filename'])or x['suffix']not in INPUT_SUFFIXES or PurePosixPath(x['filename']).suffix.lower()!=x['suffix']:raise ProtocolError('runner_input_name_invalid')
   if type(x['sha256'])is not str or not re.fullmatch('[a-f0-9]{64}',x['sha256'])or type(x['bytes'])is not int or not 0<x['bytes']<=MAX_ARTIFACT:raise ProtocolError('runner_input_size_invalid')
   total+=x['bytes']
  for kind in ('spec','letter'):
   indices=sorted(x['index']for x in sources if x['kind']==kind)
   if indices!=list(range(len(indices))):raise ProtocolError('runner_input_index_invalid')
  if total>MAX_TOTAL:raise ProtocolError('runner_inputs_too_large')
 return value


class KnownCardTarget(TypedDict):
    """One URL bound to its zero-based original position index."""

    index: int
    url: str


class KnownCardsPayload(TypedDict):
    """Validated frontier structure; PositionIn validates each native record later."""

    positions: list[dict]
    targets: list[KnownCardTarget]
    extract: bool
    network_diagnostic: NotRequired[bool]


MAX_KNOWN_CARD_TARGETS = 2
MAX_KNOWN_CARD_URL_LENGTH = 4096


def known_cards_payload(value: object) -> KnownCardsPayload:
    """Validate exact keys, index coverage, and distinct credential-free HTTPS URLs.

    Returns the original payload without deriving URLs or changing source data.
    ProtocolError rejects malformed values before persistence or transport. The
    final cast follows runtime validation of every declared structural field;
    native PositionIn validation remains the executor's separate responsibility.
    """
    fields = {"positions", "targets", "extract"}
    if type(value) is not dict or set(value) not in (fields, fields | {"network_diagnostic"}):
        raise ProtocolError("runner_known_cards_invalid")
    positions = value["positions"]
    targets = value["targets"]
    if (
        type(positions) is not list
        or not 1 <= len(positions) <= MAX_KNOWN_CARD_TARGETS
        or any(type(position) is not dict for position in positions)
        or type(targets) is not list
        or len(targets) != len(positions)
        or type(value["extract"]) is not bool
    ):
        raise ProtocolError("runner_known_cards_invalid")
    if "network_diagnostic" in value and (
        value["network_diagnostic"] is not True or len(targets) != 1 or value["extract"]
    ):
        raise ProtocolError("runner_known_cards_diagnostic_invalid")
    seen_indices: set[int] = set()
    seen_urls: set[str] = set()
    for target in targets:
        if (
            type(target) is not dict
            or set(target) != {"index", "url"}
            or type(target["index"]) is not int
            or not 0 <= target["index"] < len(positions)
            or target["index"] in seen_indices
        ):
            raise ProtocolError("runner_known_cards_invalid")
        url = target["url"]
        try:
            if (
                type(url) is not str
                or not 1 <= len(url) <= MAX_KNOWN_CARD_URL_LENGTH
                or re.search(r"[\\\x00-\x20\x7f]", url)
            ):
                raise ValueError()
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.fragment
                or parsed.port not in (None, 443)
                or url in seen_urls
            ):
                raise ValueError()
        except ValueError:
            raise ProtocolError("runner_known_card_url_invalid") from None
        seen_indices.add(target["index"])
        seen_urls.add(url)
    return cast(KnownCardsPayload, value)


def known_card_diagnostic_operation(job: str, url: str) -> str:
    """Derive the opted-in native operation ID from a job and its sealed exact target.

    CONTROL can verify the same binding without introducing another request
    or treating a diagnostic as authority to repeat a card operation.
    """
    return digest(["known-card-netlog-v1", identifier(job), url])[:32]


def new_capture_payload(value: object) -> dict:
    """Validate a closed server-stamped command without treating JSON as capability.

    The original known-card DTO remains unchanged. The executor independently
    binds actor/source/time to its authenticated claim before issuing authority.
    """
    if type(value) is not dict or set(value) != {"positions", "targets", "extract", "authorization"}:
        raise ProtocolError("runner_new_capture_invalid")
    known_cards_payload({key: value[key] for key in ("positions", "targets", "extract")})
    from .search.known_capture_intent import validate_authority
    try:
        validate_authority(value["authorization"], value["targets"])
    except ValueError:
        raise ProtocolError("runner_new_capture_invalid") from None
    return value
