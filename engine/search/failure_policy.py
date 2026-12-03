from __future__ import annotations
"""Source-bound failures and passive, finite shared-route corroboration."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from inspect import currentframe
from types import FrameType, TracebackType
from typing import Literal
import re
import time


STRUCTURAL_CARD_FAILURE_CODES = frozenset({
    'ERR_CONNECTION_CLOSED', 'ERR_CONNECTION_RESET',
    'ERR_CONNECTION_REFUSED', 'ERR_NAME_NOT_RESOLVED',
})


class ResearchControlError(RuntimeError):
    """Job/service/defer/persistence control flow must never become site refusal."""
    pass


# Only native code identities relevant to the research route; no source reads.
_FAILURE_FRAME_FILES = frozenset({
    'engine/app.py', 'engine/llm.py', 'engine/browser.py', 'engine/pipeline.py',
    'engine/search/failure_policy.py', 'engine/search/agent.py',
    'engine/search/acquisition_scheduler.py', 'engine/search/acquisition_frontier.py',
    'engine/search/acquisition_lease.py', 'engine/search/catalogue.py',
    'engine/search/catalogue_producer.py', 'engine/search/card_attachments.py',
    'engine/search/card_link_discovery.py', 'engine/search/search_engine.py',
    'engine/search/http_card.py', 'engine/search/literal_card_quote.py',
    'engine/search/factory_reference.py', 'engine/search/session.py', 'engine/search/search_route.py',
})


def _unexpected_provenance(error, binding=None):
    """Finite metadata observer: never format an exception or load source lines."""
    import json, os, re
    try:
        root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        root = os.path.normpath(root) + os.sep
        frames = []
        tb = BaseException.__traceback__.__get__(error)
        for _ in range(64):
            if tb is None: break
            code = tb.tb_frame.f_code
            filename, function, line = code.co_filename, code.co_name, tb.tb_lineno
            if type(filename) is str and filename.startswith(root):
                relative = filename[len(root):].replace(os.sep, '/')
                if (relative in _FAILURE_FRAME_FILES and type(function) is str
                    and re.fullmatch(r'(?:[A-Za-z_][A-Za-z_0-9]{0,79}|<genexpr>|<lambda>|<listcomp>)', function)
                    and type(line) is int and 0 < line <= 10000000):
                    frames.append(dict(file=relative, function=function, line=line))
                    frames = frames[-8:]
            tb = tb.tb_next
        clean = {}
        if type(binding) is dict:
            for key in ('job_id', 'product_id', 'task_id', 'operation_id'):
                value = binding.get(key)
                if type(value) is str and re.fullmatch(r'[0-9a-f]{12,64}', value): clean[key] = value
            for key in ('generation', 'position_index'):
                value = binding.get(key)
                if type(value) is int and (1 if key == 'generation' else 0) <= value <= 1000000: clean[key] = value
        result = dict(version=1, frames=frames, binding=clean)
        while len(json.dumps(result, ensure_ascii=True, separators=(',', ':')).encode()) > 2048:
            if not frames: return None
            frames.pop(0)
        return result
    except BaseException:
        return None  # A passive observer can never replace the original stop.


def control_failure_observation(error, *, global_remaining=None):
    """Passive bounded observer; never authority and never exception text/locals."""
    import json, math, re
    try:
        def number(value):
            return round(value, 6) if type(value) in (int, float) and math.isfinite(value) and abs(value) <= 1000000000 else None
        from .session import SearchBudgetExceeded, ResearchProgressError
        classes={ResearchControlError:'ResearchControlError',ResearchInternalFailure:'ResearchInternalFailure',
                 SearchServiceUnavailable:'SearchServiceUnavailable',SearchQueryFailed:'SearchQueryFailed',
                 SearchCapacityDeferred:'SearchCapacityDeferred',SearchBudgetExceeded:'SearchBudgetExceeded',
                 ResearchProgressError:'ResearchProgressError'}
        name=classes.get(type(error),'ResearchControlError' if isinstance(error,ResearchControlError) else 'Exception')
        result=dict(version=1, error_class=name,
                    global_remaining_seconds=number(global_remaining), budget_context='UNKNOWN')
        raw=getattr(error,'_budget_observation',None)
        if type(raw) is dict and raw.get('cause') in {'cancelled','deadline_expired','below_minimum'}:
            result['budget_context']=dict(cause=raw['cause'],effective_remaining_seconds=number(raw.get('effective_remaining_seconds')),minimum_seconds=number(raw.get('minimum_seconds')))
        provenance=_unexpected_provenance(error)
        result['frames']=(provenance or {}).get('frames',[])
        from ..browser_transport_trace import owned_browser_diagnostic
        owned=owned_browser_diagnostic(getattr(error,'_kac_owned_browser_failure',None))
        if owned is not None:result['owned_browser_failure']=owned
        while len(json.dumps(result,separators=(',',':')).encode())>2048:
            if not result['frames']:return None
            result['frames'].pop(0)
        return result
    except BaseException:return None


def record_control_failure(job, error, *, global_remaining=None):
    """First separate diagnostic wins; existing first_stop is never touched."""
    try:
        if 'control_failure_diagnostic' not in job:
            value=control_failure_observation(error,global_remaining=global_remaining)
            if value is not None:job.setdefault('control_failure_diagnostic',value)
    except BaseException:pass


class ResearchInternalFailure(ResearchControlError):
    """Unclassified application failure; never permission to replay paid work."""
    def __init__(self, stage, error, *, url='', binding=None):
        import re
        self.stage = stage if stage in {'collector','research_row','card_adapter','discovery_adapter',
            'offer_callback','observation_callback','identity_callback','pipeline'} else 'pipeline'
        name = type(error).__name__
        self.error_type = name if re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,79}', name) else 'Exception'
        from urllib.parse import urlsplit,urlunsplit
        try:
            parsed=urlsplit(url if isinstance(url,str) else '')
            host=parsed.hostname or ''
            port=f':{parsed.port}' if parsed.port else ''
            self.url=urlunsplit((parsed.scheme,host+port,parsed.path,'','')) if parsed.scheme in {'http','https'} and host else ''
        except ValueError:
            self.url=''
        self.observed_at = time.time()
        self.code = 'internal_error'
        try: self._provenance = _unexpected_provenance(error, binding)
        except BaseException: self._provenance = None
        try:
            from ..browser_transport_trace import owned_browser_diagnostic
            self._owned_browser_failure=owned_browser_diagnostic(getattr(error,'_kac_owned_browser_failure',None))
        except BaseException: self._owned_browser_failure=None
        super().__init__('Внутренняя ошибка обработки; новые проверки остановлены, сохранённые результаты доступны')

    def diagnostic(self):
        result = dict(code=self.code, reason=str(self), url=self.url, failure_source='application',
            failure_scope='global', failure_cause='programming_failure', retryable=False,
            failure_stage=self.stage, failure_error_type=self.error_type, observed_at=self.observed_at)
        if self._provenance is not None:
            import copy
            result['failure_provenance'] = copy.deepcopy(self._provenance)
        if self._owned_browser_failure is not None:
            import copy
            result['owned_browser_failure']=copy.deepcopy(self._owned_browser_failure)
        return result



SUPPLIER_TIMEOUT_REASON = 'supplier_card_network_timeout'
NAVIGATION_REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})
# Upper bound for an individual measured call, including dispatch delay.
_MAX_SUPPLIER_TIMEOUT_SECONDS = 120
_SUPPLIER_TIMEOUT_STAGES = {
    'ConnectTimeout': 'http_connect',
    'ReadTimeout': 'http_read',
    'WriteTimeout': 'http',
    'PoolTimeout': 'http',
    'TimeoutException': 'http',
    'NavigationTimeout': 'browser_navigation',
    'SearchBudgetExceeded': 'http_allocation',
}


@dataclass(frozen=True)
class SupplierTimeoutBinding:
    """Private correlation for exactly one recorded canary capture."""

    job_id: str
    operation_id: str
    host: str
    url: str


@dataclass(frozen=True)
class NavigationTimeoutDocument:
    """Version-one observations from the failed goto before recovery or cleanup."""

    request: Literal['observed', 'not_observed', 'unknown'] = 'unknown'
    response: Literal['observed', 'not_observed', 'unknown'] = 'unknown'
    status: int | None = None

    def payload(self) -> dict:
        """Serialize only observations, with commit unconfirmed on the reliable timeout path."""
        result = dict(version=1, request=self.request, response=self.response,
                      commit='unknown' if self.request == 'unknown' else 'unconfirmed')
        if self.status is not None:
            result['http_status'] = self.status
        return result


@dataclass(frozen=True)
class SupplierTimeoutEvidence:
    """One typed failure at the real transport boundary, prior to cleanup."""

    binding: SupplierTimeoutBinding
    timeout_class: str
    elapsed_seconds: float | None
    document: NavigationTimeoutDocument | None = None


_supplier_timeout_binding: ContextVar[SupplierTimeoutBinding | None] = ContextVar(
    'recorded_supplier_timeout_binding', default=None,
)


@contextmanager
def recorded_supplier_timeout_scope(job_id: str | None, operation_id: str, host: str, url: str):
    """Correlate transport evidence within one private canary, isolated from other callers."""
    binding = None
    if job_id is not None:
        from .product_identity import canonical_card_url, card_host

        canonical = canonical_card_url(url)
        if canonical and card_host(canonical) == host:
            binding = SupplierTimeoutBinding(job_id, operation_id, host, canonical)
    token = _supplier_timeout_binding.set(binding)
    try:
        yield binding
    finally:
        _supplier_timeout_binding.reset(token)


def supplier_timeout_active() -> bool:
    """Tell the supplier adapter whether to measure the current canary call."""
    return _supplier_timeout_binding.get() is not None


RECORDED_CAPTURE_FAILURE_REASON = 'refresh_failed'
_CAPTURE_SETUP_TYPES = {OSError, PermissionError, FileNotFoundError, TypeError, ValueError}
_CAPTURE_PROCESSING_TYPES = {OSError, TypeError, ValueError, KeyError}
_CAPTURE_FAILURE_TYPES = {
    'pre_supplier_adapter': {kind.__name__ for kind in _CAPTURE_SETUP_TYPES} | {'PlaywrightError'},
    'supplier_adapter': {'PlaywrightError', 'RemoteProtocolError', 'LocalProtocolError', 'ProxyError'},
    'local_processing': {kind.__name__ for kind in _CAPTURE_PROCESSING_TYPES},
}


_MAX_CAPTURE_PROPAGATION_FRAMES = 64


@dataclass(frozen=True)
class _CaptureFailureObservation:
    """Hold bounded in-memory evidence of the original raise and its active callers."""

    error: Exception
    stage: str
    error_type: str
    traceback_nodes: frozenset[TracebackType]
    callers: tuple[tuple[FrameType, int], ...]


def _observe_capture_propagation(error: Exception, stage: str, kind: str) -> _CaptureFailureObservation | None:
    """Remember the witnessed traceback nodes and the ordered, suspended caller sites."""
    traceback = error.__traceback__
    nodes = set()
    for _ in range(_MAX_CAPTURE_PROPAGATION_FRAMES):
        if traceback is None:
            break
        nodes.add(traceback)
        traceback = traceback.tb_next
    if not nodes or traceback is not None:
        return None

    frame = currentframe()
    if frame is None:
        return None
    frame = frame.f_back
    callers = []
    for _ in range(_MAX_CAPTURE_PROPAGATION_FRAMES):
        if frame is None:
            break
        callers.append((frame, frame.f_lasti))
        frame = frame.f_back
    return _CaptureFailureObservation(error, stage, kind, frozenset(nodes), tuple(reversed(callers)))


def _matches_capture_propagation(error: Exception, evidence: _CaptureFailureObservation) -> bool:
    """Require the final exception to unwind through the same active call sites in order."""
    if error is not evidence.error:
        return False
    callers = iter(evidence.callers)
    traceback = error.__traceback__
    for _ in range(_MAX_CAPTURE_PROPAGATION_FRAMES):
        if traceback is None:
            return False
        if traceback in evidence.traceback_nodes:
            return True
        if not any(frame is traceback.tb_frame and offset == traceback.tb_lasti for frame, offset in callers):
            return False
        traceback = traceback.tb_next
    return False


@dataclass
class _RecordedCaptureFailure:
    """Hold only the current canary's last attributed exception until settlement."""

    binding: SupplierTimeoutBinding
    adapter_calls: int = 0
    blocked: bool = False
    evidence: _CaptureFailureObservation | None = None


_recorded_capture_failure: ContextVar[_RecordedCaptureFailure | None] = ContextVar(
    'recorded_capture_failure', default=None,
)


@contextmanager
def recorded_capture_failure_scope(binding: SupplierTimeoutBinding | None):
    """Reuse the nominated canary's exact job, operation, supplier and card binding."""
    state = _RecordedCaptureFailure(binding) if binding is not None else None
    token = _recorded_capture_failure.set(state)
    try:
        yield
    finally:
        if state is not None:
            state.blocked = True
            state.evidence = None
        _recorded_capture_failure.reset(token)


def discard_recorded_capture_failure() -> None:
    """Invalidate attribution after evidence of recovery or secondary cleanup failure."""
    state = _recorded_capture_failure.get()
    if state is not None:
        state.blocked = True
        state.evidence = None


def _capture_failure_type(error: Exception, stage: str, host: str, wire_url: str | None) -> str | None:
    """Map exact exception classes only, requiring the same HTTP request where applicable."""
    kind = type(error)
    if stage == 'local_processing':
        return kind.__name__ if kind in _CAPTURE_PROCESSING_TYPES else None
    from playwright.sync_api import Error as PlaywrightError

    if stage == 'pre_supplier_adapter':
        if kind is PlaywrightError:
            return 'PlaywrightError'
        return kind.__name__ if kind in _CAPTURE_SETUP_TYPES else None
    if wire_url is None:
        return 'PlaywrightError' if kind is PlaywrightError else None

    import httpx
    from .product_identity import canonical_card_url, card_host

    if kind not in {httpx.RemoteProtocolError, httpx.LocalProtocolError, httpx.ProxyError}:
        return None
    expected = canonical_card_url(wire_url)
    try:
        actual = canonical_card_url(str(error.request.url))
    except (RuntimeError, AttributeError):
        return None
    return kind.__name__ if expected and actual == expected and card_host(expected) == host else None


@contextmanager
def observe_recorded_capture_failure(stage: str, url: str, *, wire_url: str | None = None,
                                     continuation: bool = False):
    """Observe a narrow local boundary or exact SDK call without attesting wire delivery."""
    state = _recorded_capture_failure.get()
    if state is None or state.blocked:
        yield
        return
    from .product_identity import canonical_card_url

    state.evidence = None
    if stage == 'supplier_adapter' and not continuation:
        state.adapter_calls += 1
    try:
        yield
    except Exception as error:
        if (not state.blocked and state.adapter_calls <= 1
                and (stage != 'pre_supplier_adapter' or state.adapter_calls == 0)
                and (stage != 'supplier_adapter' or state.adapter_calls == 1)
                and canonical_card_url(url) == state.binding.url):
            kind = _capture_failure_type(error, stage, state.binding.host, wire_url)
            if kind is not None:
                state.evidence = _observe_capture_propagation(error, stage, kind)
        raise


def recorded_capture_failure_payload(error: Exception, binding: SupplierTimeoutBinding | None) -> dict | None:
    """Copy only the same escaping exception in the still-current, unrepeated reservation."""
    state = _recorded_capture_failure.get()
    if (state is None or state.binding is not binding or state.blocked
            or state.adapter_calls > 1 or state.evidence is None):
        return None
    evidence = state.evidence
    if not _matches_capture_propagation(error, evidence):
        return None
    return dict(version=1, job_id=state.binding.job_id, operation_id=state.binding.operation_id,
                stage=evidence.stage, error_type=evidence.error_type)


def validate_recorded_capture_failure(value, *, job_id=None, operation_id, outcome, reason) -> None:
    """Accept only the closed versioned detail of an exact generic-failure settlement."""
    fields = {'version', 'job_id', 'operation_id', 'stage', 'error_type'}
    if (type(value) is not dict or set(value) != fields
            or type(value['version']) is not int or value['version'] != 1
            or outcome != 'unknown' or reason != RECORDED_CAPTURE_FAILURE_REASON
            or type(value['job_id']) is not str or re.fullmatch(r'[a-f0-9]{12}', value['job_id']) is None
            or job_id is not None and value['job_id'] != job_id
            or type(value['operation_id']) is not str or re.fullmatch(r'[a-f0-9]{32}', value['operation_id']) is None
            or value['operation_id'] != operation_id
            or type(value['stage']) is not str or type(value['error_type']) is not str
            or value['error_type'] not in _CAPTURE_FAILURE_TYPES.get(value['stage'], ())):
        raise ValueError('Invalid recorded capture failure')



def _valid_supplier_elapsed(value) -> bool:
    """Accept bounded numeric durations and reject booleans and non-finite data."""
    return type(value) in (float, int) and 0 <= value <= _MAX_SUPPLIER_TIMEOUT_SECONDS


def note_supplier_timeout(error: Exception, url: str, source: str, *, wire_url: str | None = None,
                          elapsed_seconds: float | None = None, allocation: bool = False) -> None:
    """Mark a typed local timeout on the exact supplier call for this canary.

    For HTTP, verify the failed request against the individual wire target.
    The caller may identify exhaustion of its own nested allocation after
    rechecking the enclosing budget. This carries no measured wire duration.
    """
    binding = _supplier_timeout_binding.get()
    if binding is None:
        return
    import httpx
    from playwright.sync_api import TimeoutError as NavigationTimeout
    from .product_identity import canonical_card_url, card_host

    if canonical_card_url(url) != binding.url:
        return
    if source == 'supplier_http' and isinstance(error, httpx.TimeoutException):
        expected_url = canonical_card_url(wire_url or url)
        try:
            actual_url = canonical_card_url(str(error.request.url))
        except (RuntimeError, AttributeError):
            return
        if not expected_url or actual_url != expected_url or card_host(expected_url) != binding.host:
            return
        timeout_class = 'SearchBudgetExceeded' if allocation else type(error).__name__
        if _SUPPLIER_TIMEOUT_STAGES.get(timeout_class) not in {'http', 'http_connect', 'http_read', 'http_allocation'}:
            return
    elif source == 'supplier_navigation' and isinstance(error, NavigationTimeout) and not allocation:
        timeout_class = 'NavigationTimeout'
    else:
        return

    duration = None
    if not allocation and _valid_supplier_elapsed(elapsed_seconds):
        duration = round(elapsed_seconds, 6)
    error._kac_supplier_timeout = SupplierTimeoutEvidence(binding, timeout_class, duration)


def note_navigation_timeout_document(error: Exception, document: NavigationTimeoutDocument) -> None:
    """Attach the pre-cleanup document snapshot only to the same measured canary timeout."""
    evidence = getattr(error, '_kac_supplier_timeout', None)
    if (type(evidence) is SupplierTimeoutEvidence and evidence.binding is _supplier_timeout_binding.get()
            and evidence.timeout_class == 'NavigationTimeout' and evidence.document is None):
        error._kac_supplier_timeout = replace(evidence, document=document)


def supplier_timeout_payload(error: Exception, binding: SupplierTimeoutBinding | None) -> dict | None:
    """Project private details only from the accepted final failed transport of this capture."""
    if binding is None:
        return None
    context = getattr(error, '_kac_supplier_failure', None)
    if (type(context) is not FailureContext or context.cause != 'network_timeout'
            or context.scope != 'local' or context.host != binding.host or context.route_context):
        return None
    evidence = context.supplier_timeout
    if type(evidence) is not SupplierTimeoutEvidence or evidence.binding is not binding:
        return None
    stage = _SUPPLIER_TIMEOUT_STAGES.get(evidence.timeout_class)
    if stage is None or context.source != ('supplier_navigation' if stage == 'browser_navigation' else 'supplier_http'):
        return None
    result = dict(job_id=binding.job_id, operation_id=binding.operation_id,
                  stage=stage, timeout_class=evidence.timeout_class)
    if evidence.elapsed_seconds is not None:
        result['elapsed_seconds'] = evidence.elapsed_seconds
    if evidence.document is not None:
        result['document'] = evidence.document.payload()
    return result


def validate_supplier_timeout_payload(value, event, *, outcome: str, reason: str) -> None:
    """Validate the optional detail against its exact settled native journal event."""
    required = {'job_id', 'operation_id', 'stage', 'timeout_class'}
    if (type(value) is not dict or not required <= value.keys() <= required | {'elapsed_seconds', 'document'}
            or event is None or event['state'] != 'settled'
            or outcome != 'network_error' or reason != SUPPLIER_TIMEOUT_REASON
            or type(value['job_id']) is not str or re.fullmatch(r'[a-f0-9]{12}', value['job_id']) is None
            or value['operation_id'] != event['operation_id']
            or type(value['timeout_class']) is not str
            or value['timeout_class'] not in _SUPPLIER_TIMEOUT_STAGES
            or value['stage'] != _SUPPLIER_TIMEOUT_STAGES[value['timeout_class']]):
        raise ValueError('Invalid recorded supplier timeout')
    if 'elapsed_seconds' in value and (
            value['stage'] == 'http_allocation' or not _valid_supplier_elapsed(value['elapsed_seconds'])):
        raise ValueError('Invalid recorded supplier timeout duration')
    if 'document' in value:
        if value['stage'] != 'browser_navigation':
            raise ValueError('Document observations require a browser timeout')
        validate_navigation_timeout_document(value['document'])


def validate_navigation_timeout_document(value) -> None:
    """Accept only versioned, coherent observations from the main document of a failed goto."""
    required = {'version', 'request', 'response', 'commit'}
    if (type(value) is not dict or not required <= value.keys() <= required | {'http_status'}
            or type(value['version']) is not int or value['version'] != 1
            or any(type(value[name]) is not str for name in ('request', 'response', 'commit'))
            or (value['request'], value['response'], value['commit']) not in {
                ('unknown', 'unknown', 'unknown'),
                ('not_observed', 'not_observed', 'unconfirmed'),
                ('observed', 'not_observed', 'unconfirmed'),
                ('observed', 'observed', 'unconfirmed'),
            }):
        raise ValueError('Invalid navigation timeout document')
    if 'http_status' in value and (
            value['response'] != 'observed' or type(value['http_status']) is not int
            or not 100 <= value['http_status'] <= 599 or value['http_status'] in NAVIGATION_REDIRECT_STATUS):
        raise ValueError('Invalid navigation timeout document status')


@dataclass(frozen=True)
class FailureContext:
    source: str
    scope: str
    cause: str
    observed_at: float
    status: int | None = None
    host: str = ''
    route_context: str = ''
    transport_error_code: str = ''
    supplier_timeout: SupplierTimeoutEvidence | None = None

    def diagnostic(self, reason, *, code=None):
        """Project the existing health fields for caller diagnostics."""
        result = dict(code=code or self.cause, reason=reason, url='',
                      failure_source=self.source, failure_scope=self.scope,
                      failure_cause=self.cause, observed_at=self.observed_at)
        if self.status is not None:
            result['http_status'] = self.status
        if self.host:
            result['failure_host'] = self.host
        if self.transport_error_code:
            result['transport_error_code'] = self.transport_error_code
        return result


def supplier_card_transport_diagnostic(error,host):
    """Only source-annotated supplier I/O, never exception-message inference."""
    import math,re
    import httpx
    from playwright.sync_api import Error as NavigationError,TimeoutError as NavigationTimeout
    if isinstance(error,ResearchControlError) or isinstance(error,httpx.ProxyError):return None
    context=getattr(error,'_kac_supplier_failure',None)
    if type(context) is not FailureContext or context.scope!='local' or context.host!=host or context.route_context:return None
    if context.source not in {'supplier_http','supplier_navigation'}:return None
    if type(context.observed_at) not in (int,float) or not math.isfinite(context.observed_at) or not 0<context.observed_at<=time.time()+300:return None
    if context.status is not None and (type(context.status) is not int or not 100<=context.status<=599):return None
    if type(context.transport_error_code) is not str or context.transport_error_code and not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,79}',context.transport_error_code):return None
    wrapped_http=isinstance(error,NavigationError) and context.source=='supplier_http' and context.transport_error_code in {'ConnectTimeout','ReadTimeout','WriteTimeout','PoolTimeout','ConnectError','ReadError','WriteError','CloseError'}
    if context.source=='supplier_http' and not wrapped_http:
        if not isinstance(error,(httpx.TimeoutException,httpx.NetworkError,httpx.HTTPStatusError)):return None
        try:
            from urllib.parse import urlsplit
            request=error.response.request if isinstance(error,httpx.HTTPStatusError) else error.request
            actual=urlsplit(str(request.url))
            if actual.scheme not in {'http','https'} or actual.username or actual.password or not ((actual.hostname or '').lower().removeprefix('www.')==host or (actual.hostname or '').lower().endswith('.'+host)):return None
        except (RuntimeError,ValueError,AttributeError):return None
    elif not isinstance(error,NavigationError):return None
    reasons={'network_timeout':'Поставщик не ответил в выделенное время; наличие товара не установлено',
        'network_error':'Соединение с поставщиком не установлено или прервано; наличие товара не установлено',
        'http_forbidden':'HTTP403: поставщик запретил доступ к карточке; наличие товара не установлено',
        'http_rate_limited':'HTTP429: поставщик ограничил запросы; проверка отложена',
        'http_unavailable':'Сайт поставщика временно недоступен; наличие товара не установлено',
        'bot_protection':'Защита поставщика от ботов не позволила проверить карточку'}
    cause=context.cause
    if cause not in reasons:return None
    if cause=='network_timeout' and not isinstance(error,(httpx.TimeoutException,NavigationTimeout)):return None
    if wrapped_http and (cause=='network_timeout')!=(context.transport_error_code.endswith('Timeout')):return None
    if cause=='network_error' and not isinstance(error,(httpx.NetworkError,NavigationError)):return None
    if cause.startswith('http_') or cause=='bot_protection':
        expected=(context.status==403 if cause in {'http_forbidden','bot_protection'} else context.status==429 if cause=='http_rate_limited' else type(context.status) is int and context.status>=500)
        if not expected:return None
        if isinstance(error,httpx.HTTPStatusError) and error.response.status_code!=context.status:return None
    elif isinstance(error,httpx.HTTPStatusError):return None
    return context.diagnostic(reasons[cause],code='supplier_card_'+cause)


@dataclass(frozen=True)
class SearchTransportAttempt:
    error_type: str
    observed_at: float
    elapsed_seconds: float
    retryable: bool
    transport_category: str = 'unknown'
    transport_errno: int | None = None
    transport_http_status: int | None = None

    def diagnostic(self):
        from dataclasses import asdict
        return asdict(self)


@dataclass(frozen=True)
class SearchTransportReport:
    operation_id: str
    attempt_count: int
    failures: tuple[SearchTransportAttempt, ...]
    elapsed_seconds: float
    response_status: int | None = None
    response_failures: tuple[SearchResponseAttempt, ...] = ()

    def diagnostic(self):
        return dict(search_operation_id=self.operation_id,
                    search_transport_attempt_count=self.attempt_count,
                    search_transport_failure_count=len(self.failures),
                    search_transport_attempts=[a.diagnostic() for a in self.failures],
                    search_transport_elapsed_seconds=self.elapsed_seconds,
                    response_status=self.response_status,
                    search_response_failures=[dict(xml_code=a.xml_code,http_status=a.http_status,
                        observed_at=a.observed_at,elapsed_seconds=a.elapsed_seconds,hint=a.hint)
                        for a in self.response_failures])


@dataclass(frozen=True)
class SearchResponseAttempt:
    xml_code: str
    http_status: int
    observed_at: float
    elapsed_seconds: float
    hint: str


class SearchQueryFailed(ResearchControlError):
    """Confirmed XMLRiver per-query failure, independent of provider/global health."""
    def __init__(self, xml_code, *, status=200, hint='query_upstream_failure', retryable=None):
        self.context = FailureContext('search_api', 'query', 'query_response_failure', time.time(), status)
        self.xml_code = xml_code
        self.hint = hint
        self.retryable = xml_code == '500' if retryable is None else retryable
        self.code = 'search_query_failed'
        super().__init__('Поисковый запрос не завершён; требуется проверка, наличие товара неизвестно')

    def diagnostic(self):
        result = self.context.diagnostic(str(self), code=self.code)
        result.update(search_xml_error_code=self.xml_code, search_response_hint=self.hint,
                      search_response_retryable=self.retryable)
        report = getattr(self, 'search_transport_report', None)
        if report is not None:
            result.update(report.diagnostic())
        return result


class SearchCapacityDeferred(SearchQueryFailed):
    """Documented temporary XMLRiver channels; not an account/global fatal stop."""
    def __init__(self, *, status=200, observed_at=None, reused=False):
        super().__init__('111', status=status, hint='temporary_capacity', retryable=True)
        self.context = FailureContext('search_api', 'provider', 'temporary_capacity', observed_at or time.time(), status)
        self.code = 'search_capacity_deferred'
        self.reused = reused
        self.args = ('Поисковый API временно занят; дальнейший поиск отложен, наличие товара неизвестно',)

    def diagnostic(self):
        result = super().diagnostic()
        result['search_capacity_reused'] = self.reused
        return result


_SEARCH_VALIDATION_BRANCHES=frozenset({'content_encoding','response_size','json_decode','unicode_decode','payload_type',
    'balance_type','balance_nonfinite','capability_shape','engine_flags','structure_exception'})


class SearchServiceUnavailable(ResearchControlError):
    """A configured search service failed; response bodies never become reasons."""
    def __init__(self, category, *, status=None, xml_code=None, transport_attempts=(), transport_elapsed_seconds=None, validation_branch=None):
        self.validation_branch = validation_branch if (type(category) is str and category=='invalid_structure'
            and type(validation_branch) is str and validation_branch in _SEARCH_VALIDATION_BRANCHES) else None
        self.transport_attempts = tuple(transport_attempts)
        self.transport_elapsed_seconds = transport_elapsed_seconds
        observed = self.transport_attempts[0].observed_at if self.transport_attempts else time.time()
        self.context = FailureContext('search_api', 'global', category, observed, status)
        self.xml_code = xml_code
        self.code = 'search_service_unavailable'
        reason = {'account_balance':'Недостаточно баланса поискового API; задание остановлено',
                  'account_access':'Поисковый API отклонил доступ; проверьте ключ и права аккаунта',
                  'engine_unavailable':'Основной и резервный поиск отключены у провайдера; задание остановлено',
                  'selected_engine_unavailable':'Выбранный поиск Google отключён у провайдера; задание остановлено',
                  'rate_limit':'Поисковый API ограничил запросы; задание остановлено'}.get(
                      category,'Поисковый API не подтвердил успешный ответ; задание остановлено')
        super().__init__(reason
                         + (f' (HTTP {status})' if status is not None else ''))

    def diagnostic(self):
        result = self.context.diagnostic(str(self), code=self.code)
        result['search_error_category'] = self.context.cause
        branch=getattr(self,'validation_branch',None)
        if (type(self.context.cause) is str and self.context.cause=='invalid_structure'
            and type(branch) is str and branch in _SEARCH_VALIDATION_BRANCHES):
            result['search_validation_branch']=branch
        attempts = getattr(self, 'transport_attempts', ())
        if attempts:
            result['search_transport_attempt_count'] = len(attempts)
            result['search_transport_attempts'] = [a.diagnostic() for a in attempts]
            result['search_transport_elapsed_seconds'] = self.transport_elapsed_seconds
        report = getattr(self, 'search_transport_report', None)
        if report is not None:
            result.update(report.diagnostic())
        if self.xml_code is not None:
            result['search_xml_error_code'] = self.xml_code
        return result


class SharedRouteUnavailable(SearchServiceUnavailable):
    def __init__(self, observations):
        self.context = FailureContext('local_system', 'global', 'shared_route_unavailable', time.time())
        self.code = 'shared_route_unavailable'
        self.xml_code = None
        self.observations = tuple(observations)
        RuntimeError.__init__(self, 'Общий маршрут недоступен: независимые проверки подтвердили ошибку прокси')

    def diagnostic(self):
        result = self.context.diagnostic(str(self), code=self.code)
        result['route_observation_hosts'] = sorted({o.host for o in self.observations})
        result['route_observation_count'] = len(self.observations)
        result['route_probe_count'] = 0
        return result


class RouteObservations:
    """No active probes. Only explicit same-route proxy failures corroborate."""
    def __init__(self, approved_hosts=(), *, clock=time.time):
        self.approved_hosts = frozenset(approved_hosts)
        self.clock = clock
        self.observations = []
        self.observation_budget = 3
        self.probe_budget = 0

    def observe(self, context):
        if (len(self.observations) >= self.observation_budget
                or context.source not in {'supplier_navigation', 'supplier_http'}
                or context.cause != 'proxy_connection_failure'
                or not context.route_context or context.host not in self.approved_hosts):
            return None
        now = self.clock()
        if not 0 <= now - context.observed_at <= 60:
            return None
        self.observations.append(context)
        matches = [o for o in self.observations if o.route_context == context.route_context
                   and 0 <= now - o.observed_at <= 60]
        return SharedRouteUnavailable(matches) if len({o.host for o in matches}) >= 2 else None
