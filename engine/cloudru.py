"""Cloud.ru transport and bounded compatible-model failover."""
from __future__ import annotations

import json
import logging
import re

import httpx

from .config import settings
from .llm import (LLMAccountError, LLMUnavailable, LLMOperationFailed, provider_http_failure, provider_usage, ModelOutputInvalid, _completion_text, _parse_model_json, _REQUEST_GUARD,
                  _deepseek_image_block, _extract_json, guarded_llm,
                  model_transport_timeout, MODEL_OPERATION_TIMEOUT_SECONDS)
from .provider_transport import ProviderAttempt, provider_post
from .telemetry import record_llm_usage, timed_call, record_stage


_LOG = logging.getLogger(__name__)
_ERROR_BODY_LIMIT = 16 * 1024
_OFFICIAL_HOST = 'foundation-models.api.cloud.ru'
_COMPLETIONS_PATH = '/v1/chat/completions'
# Retain the former fixed label for historical usage events.
GIGA_CARD_MODEL = 'ai-sage/GigaChat3-10B-A1.8B'
_ERROR_CODES = frozenset({
    'model_not_found', 'invalid_request', 'invalid_provider_config',
    'all_providers_exhausted', 'internal_error', 'rate_limit_exceeded',
    'invalid_api_key', 'permission_denied', 'insufficient_quota',
})
_ERROR_TYPES = frozenset({
    'invalid_request_error', 'server_error', 'authentication_error',
    'permission_error', 'rate_limit_error',
})
_MODEL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*){0,2}')
_ID = re.compile(r'(?:[0-9a-f]{16}|[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})', re.I)


def _official_completions(url: str) -> bool:
    """Recognize the fixed HTTPS completion route without preserving configured URL text."""
    return url in {f'https://{_OFFICIAL_HOST}{_COMPLETIONS_PATH}',
                   f'https://{_OFFICIAL_HOST}:443{_COMPLETIONS_PATH}'}


class CardExtractionModelInvalid(LLMUnavailable):
    """The configured strict-card identifier is malformed; no request was sent."""

    def __init__(self):
        """Report a safe configuration error without exposing the configured value."""
        super().__init__('Некорректный ID модели в CLOUDRU_CARD_EXTRACTION_MODEL')

    def diagnostic(self):
        """Give the existing service receipt an explicit configuration failure type."""
        return {**super().diagnostic(), 'code': 'card_extraction_model_invalid',
                'failure_cause': 'card_extraction_model_invalid'}


def configured_card_model_id() -> str | None:
    """Validate the configured ID, using the existing durable usage label length limit."""
    model = settings.cloudru_card_extraction_model
    if model == '':
        return None
    if type(model) is not str or len(model) > 128 or not _MODEL_ID.fullmatch(model):
        raise CardExtractionModelInvalid()
    return model


def active_card_model_id() -> str | None:
    """Resolve the opt-in only on the official direct Cloud.ru executor route."""
    endpoint = settings.cloudru_base_url.rstrip('/') + '/chat/completions'
    if (settings.runner_role != 'executor' or settings.llm_provider.lower() != 'cloudru'
            or not _official_completions(endpoint) or settings.cloudru_proxy_server.strip()):
        return None
    return configured_card_model_id()


def gigachat_card_configured() -> bool:
    """Keep the original route probe available while deriving opt-in from the configured ID."""
    return active_card_model_id() is not None


def _error_fields(response: httpx.Response) -> dict[str, str]:
    """Classify a small JSON error envelope and retain only recognized code/type values."""
    content_types = response.headers.get_list('content-type')
    if len(content_types) != 1 or len(content_types[0]) > 128:
        return {'body_kind': 'non_json'}
    media_type = content_types[0].partition(';')[0].strip().lower()
    if media_type not in {'application/json', 'application/problem+json'}:
        return {'body_kind': 'non_json'}
    try:
        raw = response.content
    except httpx.ResponseNotRead:
        return {'body_kind': 'unavailable'}
    if len(raw) > _ERROR_BODY_LIMIT:
        return {'body_kind': 'too_large'}
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return {'body_kind': 'invalid_json'}
    error = body.get('error') if type(body) is dict else None
    fields = {'body_kind': 'json'}
    if type(error) is dict:
        for key, allowed in (('code', _ERROR_CODES), ('type', _ERROR_TYPES)):
            value = error.get(key)
            if type(value) is str and value in allowed:
                fields['provider_' + key] = value
    return fields


def _http_error_diagnostic(response: httpx.Response, *, url: str, model: object,
                           job_id: object, secret: str) -> dict[str, str | int]:
    """Bind bounded observables to this Cloud.ru HTTP reply, without forwarding raw inputs."""
    fields: dict[str, str | int] = {
        'http_status': response.status_code, 'endpoint_route': 'custom_or_unrecognized',
        **_error_fields(response),
    }
    if _official_completions(url):
        fields.update(endpoint_route='official_completions', endpoint_host=_OFFICIAL_HOST,
                      endpoint_path=_COMPLETIONS_PATH)
    if type(model) is str and len(model) <= 160 and _MODEL_ID.fullmatch(model):
        fields['model_id'] = model
    if type(job_id) is str and re.fullmatch(r'[0-9a-f]{12}', job_id):
        fields['job_id'] = job_id
    for header, field in (('x-request-id', 'request_id'), ('x-correlation-id', 'correlation_id')):
        values = response.headers.get_list(header)
        if len(values) == 1 and _ID.fullmatch(values[0]):
            fields[field] = values[0]
    attempts = getattr(response, 'provider_attempts', ())
    if attempts:
        attempt = attempts[-1]
        if (type(attempt) is ProviderAttempt and attempt.provider == 'cloudru'
                and attempt.outcome == 'response' and re.fullmatch(r'[0-9a-f]{32}', attempt.logical_id)
                and attempt.ordinal in (1, 2)):
            fields.update(logical_id=attempt.logical_id, transport_attempt=attempt.ordinal)
    # A provider may echo the real credential in a header that otherwise looks valid.
    credential = secret.strip().casefold()
    return {key: value for key, value in fields.items()
            if not (isinstance(value, str) and credential and credential in value.casefold())}


def response_diagnostic(data):
    """Bounded structure only; never retain any completion or reasoning text."""
    def typename(value):
        return ('missing' if value is missing else 'null' if value is None else
                'string' if type(value) is str else 'list' if type(value) is list else
                'object' if type(value) is dict else 'number' if type(value) in (int,float) else
                'boolean' if type(value) is bool else 'other')
    missing=object()
    choices=data.get('choices',missing) if type(data) is dict else missing
    choice=choices[0] if type(choices) is list and choices else missing
    message=choice.get('message',missing) if type(choice) is dict else missing
    content=message.get('content',missing) if type(message) is dict else missing
    reasoning=message.get('reasoning_content',missing) if type(message) is dict else missing
    finish=choice.get('finish_reason',missing) if type(choice) is dict else missing
    return {'envelope_type':typename(data),'choices_type':typename(choices),
            'choice_type':typename(choice),'message_type':typename(message),
            'content_type':typename(content),'content_length':len(content) if type(content) in (str,list) else None,
            'reasoning_content_type':typename(reasoning),'reasoning_content_length':len(reasoning) if type(reasoning) is str else None,
            'finish_reason':finish if type(finish) is str and finish in ('stop','length','tool_calls','content_filter','function_call') else typename(finish)}

def _request_one(payload, timeout_seconds, *, output_kind='json'):
    """Send one routed model request and attach safe diagnostics to its typed HTTP failures."""
    guard = _REQUEST_GUARD.get()
    if guard is not None:
        guard.check()
    api_key = settings.cloudru_api_key
    if not api_key:
        raise LLMUnavailable('CLOUDRU_API_KEY не задан (.env)')
    url = settings.cloudru_base_url.rstrip('/') + '/chat/completions'
    try:
        response = provider_post(url,provider='cloudru',
            headers={'Authorization': f'Bearer {api_key}',
                     'Content-Type':'application/json'},json=payload,
            timeout=model_transport_timeout(timeout_seconds),
            proxy=settings.cloudru_proxy_server.strip() or None)
    except httpx.RequestError as error:
        from .search.session import bounded_timeout
        bounded_timeout(1)
        failure=LLMOperationFailed('transport_error')
        if hasattr(error,'provider_attempts'):failure.provider_attempts=error.provider_attempts
        raise failure from None
    if response.status_code >= 400:
        from .search.session import bounded_timeout
        bounded_timeout(1)
        failure=provider_http_failure(response.status_code,'Cloud.ru')
        if hasattr(response,'provider_attempts'):failure.provider_attempts=response.provider_attempts
        try:
            failure.cloudru_http_error = _http_error_diagnostic(
                response, url=url, model=payload.get('model'),
                job_id=getattr(guard, 'diagnostic_job_id', None), secret=api_key,
            )
        except Exception:
            # The observer is optional even if the bounded envelope cannot be read.
            failure.cloudru_http_error = {'http_status': response.status_code}
        try:
            _LOG.warning('Cloud.ru HTTP error %s', json.dumps(failure.cloudru_http_error, sort_keys=True))
        except Exception:
            # Logging must not replace the typed provider failure or its retry policy.
            pass
        raise failure
    try:
        data = response.json()
    except ValueError:
        from .search.session import bounded_timeout
        bounded_timeout(1)
        raise LLMOperationFailed('invalid_response_envelope') from None
    diagnostic=response_diagnostic(data)
    record_stage('cloudru_response_envelope',0,label=json.dumps(diagnostic,sort_keys=True))
    if not isinstance(data,dict):
        from .search.session import bounded_timeout
        bounded_timeout(1)
        failure=LLMOperationFailed('invalid_response_envelope');failure.cloudru_response_diagnostic=diagnostic
        raise failure
    record_llm_usage('cloudru', payload['model'], provider_usage(data.get('usage')))
    from .search.session import bounded_timeout
    bounded_timeout(1)  # Usage survives late-response cancellation; controls remain strict.
    try:
        result=_completion_text(data,provider='cloudru',output_kind=output_kind)
    except (LLMOperationFailed,ModelOutputInvalid) as error:
        error.cloudru_response_diagnostic=diagnostic
        raise
    result.cloudru_response_diagnostic=diagnostic
    return result


@guarded_llm
def _request(payload,timeout_seconds,*,output_kind='json',compatible_models=None,model_kind=None):
    from .cloudru_failover import candidates,run
    models=candidates(payload['model'],compatible_models,model_kind)
    return run(payload,models,model_kind,timeout_seconds,
               lambda body,budget:_request_one(body,budget,output_kind=output_kind))


@guarded_llm
def complete_json(prompt, system, smart, max_tokens, images, timeout_seconds,
                  response_schema=None, *, gigachat_card=False):
    """Use the general model or the configured ID on the approved strict-card route."""
    card_model = None
    if gigachat_card:
        from .llm import captured_request_guard
        from .search.catalogue_producer import _NATIVE_SOURCE_PRICE

        guard = captured_request_guard()
        if (images or smart or not response_schema or not _NATIVE_SOURCE_PRICE.get()
                or guard is None or guard.run_limits is not None):
            raise LLMUnavailable('Условия отправки строгого ответа карточки Cloud.ru изменились')
        card_model = active_card_model_id()
        if card_model is None:
            raise LLMUnavailable('Строгий маршрут карточки Cloud.ru отключён или недопустим')
    system = system or 'Ты помощник сметчика. Отвечай только валидным JSON.'
    if 'json' not in (system + prompt).lower():
        system += ' Ответ верни в формате JSON.'
    blocks = [{'type': 'text', 'text': prompt}]
    for path in images or []:
        block = _deepseek_image_block(path)
        block['image_url'].pop('detail', None)
        blocks.append(block)
    model = (settings.cloudru_model_vision if images else
             settings.cloudru_model_smart if smart else settings.cloudru_model_fast)
    compatible = settings.cloudru_vision_fallback_models if images else settings.cloudru_text_fallback_models
    model_kind = 'vision' if images else 'text_smart' if smart else 'text_fast'
    if card_model is not None:
        model = card_model
        compatible = None
        model_kind = None
    # Extraction is a fast JSON task. The live independent text request
    # exceeded 120s without an explicit thinking toggle; disabled completed.
    fast_deepseek = (card_model is None and not images and not smart
                    and model.casefold() == 'deepseek-ai/deepseek-v4-flash')
    # Qwen's published generation configuration uses sampling. Greedy JSON
    # decoding looped into invented metadata on the live specification pages.
    qwen_vision = (bool(images)
                   and model.casefold() == 'qwen/qwen3-vl-30b-a3b-instruct')
    content = _request({
        'model': model,
        **({'thinking': {'type': 'disabled'}} if fast_deepseek else {}),
        'max_tokens': max_tokens,
        **({'temperature': 0.7, 'top_p': 0.8} if qwen_vision else {'temperature': 0}),
        'response_format': ({'type': 'json_schema', 'json_schema': {
            'name': 'structured_result', 'strict': True, 'schema': response_schema}}
            if response_schema is not None else {'type': 'json_object'}),
        'messages': [{'role': 'system', 'content': system},
                     {'role': 'user', 'content': blocks if images else prompt}],
    }, timeout_seconds,compatible_models=compatible,model_kind=model_kind)
    from .cloudru_failover import parsed_metadata
    return parsed_metadata(_parse_model_json(content,provider='cloudru',strict=gigachat_card),content)


@timed_call('llm')
@guarded_llm
def recognize_page(path, timeout_seconds=MODEL_OPERATION_TIMEOUT_SECONDS):
    """One original page, using the model-specific prompt shown by Cloud.ru."""
    from .search.session import bounded_timeout
    guard = _REQUEST_GUARD.get()
    if guard is not None:
        guard.check()
    if not settings.cloudru_api_key:
        raise LLMUnavailable('CLOUDRU_API_KEY не задан (.env)')
    image = _deepseek_image_block(path)
    image['image_url'].pop('detail', None)
    return _request({
            'model': settings.cloudru_model_ocr, 'max_tokens': 4096,
            'temperature': 0,
            'messages': [{'role': 'user', 'content': [
                {'type': 'text', 'text': '<image><|grounding|>Convert the document to markdown.'},
                image]}],
    }, bounded_timeout(timeout_seconds), output_kind='ocr')
