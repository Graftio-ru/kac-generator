"""Closed public receipt and localized workbook text for a point photo command."""

from math import isfinite
import re

from .runner_protocol import SELECTED_CARD_PHOTO
from .search.catalogue import safe_deferred_check

REASONS = {
    'awaiting_admission': 'Ожидает проверки выбранной карточки',
    'transport_outcome_unknown': 'Результат операции неизвестен',
    'selected_card_stale': 'Выбранное наблюдение или версия каталога изменились',
    'selected_card_unqualified': 'Исходная цена или связь с выбранным товаром не подтверждена',
    'card_pending_unknown': 'Предыдущая операция карточки остаётся открытой',
    'catalogue_admission_refused': 'Каталог не предоставил право на проверку карточки',
    'supplier_method_requires_configuration': 'Для выбранной карточки требуется подтверждённый браузерный способ',
    'supplier_method_control_unavailable': 'Способ получения карточки не подтверждён системой управления',
    'supplier_cooldown': 'Допуск поставщика отложен',
    'supplier_probe_in_progress': 'Поставщик уже проверяется',
    'selected_card_cancelled': 'Проверка выбранной карточки остановлена',
    'selected_card_owner_lost': 'Право на проверку выбранной карточки утрачено',
    'selected_card_transport_failed': 'Получение выбранной карточки прервано',
    'selected_card_publication_refused': 'Новое собственное наблюдение не подтверждено каталогом',
    'selected_card_photo_unconfirmed': 'Совместная привязка текущей цены и снимка не подтверждена',
    'selected_card_processing_failed': 'Проверка карточки прервана, результат неизвестен',
    'selected_card_observed': 'Подтверждены текущая цена и снимок выбранной карточки',
}

_TRANSPORT_CHECKS = {
    'selected_document_binding_differs': ('browser_guard', False),
    'selected_document_guard_unavailable': ('browser_guard', False),
    'selected_document_method_unavailable': ('browser_guard', False),
    'selected_document_navigation_failed': ('browser_navigation', None),
    'selected_document_not_confirmed': ('browser_document', None),
}


def transport_check(code: str, request_sent: bool | None) -> dict | None:
    """Expose only witnessed browser boundaries consistent with this operation's send state."""
    witnessed = _TRANSPORT_CHECKS.get(code)
    if witnessed is None or request_sent is not witnessed[1]:
        return None
    return {'stage': witnessed[0], 'code': code}


def receipt_text(receipt: dict) -> str:
    """Render the same safe reason and durable identifiers into both native workbooks."""
    operation = receipt['operation_id'] or 'не выделена'
    sent = {False: 'не отправлен', None: 'неизвестно'}[receipt['request_sent']]
    if receipt['reason_code'] == 'selected_card_observed':
        sent = 'есть текущее наблюдение'
    text = (f"{REASONS[receipt['reason_code']]} ({receipt['reason_code']}). "
            f"Задание {receipt['job_id']}, операция {operation}, запрос: {sent}.")
    if 'transport_check' in receipt:
        diagnostic = receipt['transport_check']
        text += f" Этап: {diagnostic['stage']}, причина: {diagnostic['code']}."
    if 'supplier_check' in receipt:
        check = receipt['supplier_check']
        if check['failure_code']:
            text += f" Предыдущая причина: {check['failure_code']}."
        if check['retry_at'] is not None:
            from datetime import UTC, datetime

            # Supplier admission can represent a finite UTC timestamp beyond datetime's range.
            try:
                retry = datetime.fromtimestamp(check['retry_at'], tz=UTC).isoformat(timespec='seconds')
            except (ValueError, OverflowError, OSError):
                return text
            text += f' Следующий допуск не ранее {retry}.'
    return text


def require_receipt(envelope: dict, snapshot: dict, job: str, *, terminal: bool = False) -> dict | None:
    """Bind the one validated row to its queued input, operation, and acknowledged checkpoint."""
    row = snapshot.get('rows', [])
    if not terminal and row in ([], [None]):
        return None
    if type(row) is not list or len(row) != 1 or type(row[0]) is not dict:
        raise ValueError('selected_card_receipt_row_invalid')
    row = row[0]
    target = envelope['payload']
    value = row.get(SELECTED_CARD_PHOTO)
    required = {'job_id','operation_id','product_id','starting_observation_id','expected_revision',
                'url','reason_code','request_sent'}
    if (type(value) is not dict or not required <= value.keys()
            or value.keys() - required - {'observation','supplier_check','transport_check'}
            or snapshot.get('job_id') != job or snapshot.get('business_complete') is not False
            or snapshot.get('partial') is not True or row.get('index') != 0
            or row.get('number') != target['positions'][0]['number']
            or value['job_id'] != job or value['starting_observation_id'] != target['observation_id']
            or any(value[key] != target[key] for key in ('url','product_id','expected_revision'))
            or type(value['reason_code']) is not str or value['reason_code'] not in REASONS
            or value['request_sent'] is not None and value['request_sent'] is not False):
        raise ValueError('selected_card_receipt_invalid')
    operation = value['operation_id']
    if (operation is None and value['request_sent'] is not False or operation is not None and
            (type(operation) is not str or re.fullmatch('[a-f0-9]{32}', operation) is None)):
        raise ValueError('selected_card_operation_invalid')
    offers, candidates = row.get('offers'), row.get('candidates')
    if value['reason_code'] == 'selected_card_observed':
        observation = value.get('observation')
        if (operation is None or value['request_sent'] is not None or type(observation) is not dict
                or set(observation) != {'observation_id','amount','sale_unit','source_sha256','image_sha256'}
                or observation['observation_id'] != operation
                or type(observation['amount']) not in (int,float) or not isfinite(observation['amount'])
                or observation['amount'] <= 0 or type(observation['sale_unit']) is not str
                or not observation['sale_unit'] or len(observation['sale_unit']) > 64
                or any(type(observation[key]) is not str or re.fullmatch('[a-f0-9]{64}', observation[key]) is None
                       for key in ('source_sha256','image_sha256'))
                or type(offers) is not list or len(offers) != 1 or offers != candidates):
            raise ValueError('selected_card_observation_invalid')
        quote = offers[0]
        image = quote.get('catalogue_image') if type(quote) is dict else None
        if (type(quote) is not dict or quote.get('url') != target['url']
                or quote.get('catalogue_ref') != dict(product_id=target['product_id'], observation_id=operation)
                or quote.get('catalogue_source_sha256') != observation['source_sha256']
                or quote.get('listed_price_with_vat') != observation['amount']
                or quote.get('price_unit') != observation['sale_unit']
                or type(image) is not dict or image.get('sha256') != observation['image_sha256']):
            raise ValueError('selected_card_offer_invalid')
    elif 'observation' in value or offers != [] or candidates != []:
        raise ValueError('selected_card_refusal_contains_offer')
    if 'supplier_check' in value:
        from .search.product_identity import card_host

        check = safe_deferred_check(value['supplier_check'], card_host(target['url']))
        if (operation is None or value['request_sent'] is not False
                or value['reason_code'] != check['reason_code']):
            raise ValueError('selected_card_deferral_invalid')
    elif value['reason_code'] in {'supplier_cooldown','supplier_probe_in_progress'}:
        raise ValueError('selected_card_deferral_missing')
    if 'transport_check' in value:
        diagnostic = value['transport_check']
        if (operation is None or value['reason_code'] != 'selected_card_transport_failed'
                or type(diagnostic) is not dict or set(diagnostic) != {'stage','code'}
                or type(diagnostic['code']) is not str
                or diagnostic != transport_check(diagnostic['code'], value['request_sent'])):
            raise ValueError('selected_card_transport_check_invalid')
    return value
