"""Build review-only research downloads from an already persisted CONTROL snapshot.

These helpers never reopen a catalogue or acquire supplier, model or image
resources. Saved raw observations are disclosure, not current financial proof.
"""
from __future__ import annotations

from copy import deepcopy
import math
import re

from .runner_protocol import MAX_JSON, SELECTED_CARD_PHOTO, bounded, canonical, command, ordinary_card_checkpoints

LEASE_LOSS_REASON = (
    'Проверка прервана: выполнение задания на рабочем узле не подтверждено. '
    'Показаны только сохранённые данные; результат последней операции неизвестен.'
)
UNKNOWN_ROW_REASON = (
    'Проверка не завершена; сохранённый результат этой позиции отсутствует. '
    'Наличие товара и результат последней операции неизвестны.'
)
SAVED_COVERAGE_WARNING = (
    'Проверка не завершена. Сохранённые цены требуют проверки; '
    'непроверенные источники не подтверждают отсутствие товара.'
)


def _require(condition: bool, code: str) -> None:
    """Reject malformed stored input using a fixed code without echoing its payload."""
    if not condition:
        raise ValueError(code)


def saved_candidates(row: dict[str, object]) -> list[dict[str, object]]:
    """Keep one positive raw quote per bound observation as unqualified review data.

    Match the executor's existing saved-catalogue projection. Ignore missing or
    unbound financial facts; malformed collections fail instead of becoming an
    empty success. Clear approvals and image locators to prevent live validation
    or attachment reads, and never mutate the stored row.
    """
    _require(type(row) is dict, 'saved_report_row_invalid')
    offers: list[dict[str, object]] = []
    for field in ('candidates', 'offers'):
        values = row.get(field, [])
        _require(type(values) is list, 'saved_report_offers_invalid')
        _require(all(type(value) is dict for value in values), 'saved_report_offer_invalid')
        offers.extend(values)

    candidates: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    for offer in offers:
        reference = offer.get('catalogue_ref')
        amount = offer.get('listed_price_with_vat')
        if (
            type(reference) is not dict
            or set(reference) != {'product_id', 'observation_id'}
            or reference['product_id'] != row.get('catalogue_product_id')
            or type(reference['product_id']) is not str
            or re.fullmatch('[0-9a-f]{64}', reference['product_id']) is None
            or type(reference['observation_id']) is not str
            or re.fullmatch('[0-9a-f]{32}', reference['observation_id']) is None
            or type(amount) not in (int, float)
            or not math.isfinite(amount)
            or amount <= 0
        ):
            continue
        observation = (reference['product_id'], reference['observation_id'])
        if observation in seen:
            continue
        seen.add(observation)
        candidate = deepcopy(offer)
        candidate.update(
            price_with_vat=amount,
            normalized_price_unit='',
            unit_review_required=True,
            estimator_approval_ref={},
            estimator_approval={},
            screenshot_product='',
            screenshot_context='',
            screenshot_requisites='',
            context_capture_evidence={},
        )
        candidates.append(candidate)
    return candidates


def _source_checks(row: dict[str, object]) -> list[dict[str, object]]:
    """Keep persisted site checks, marking unfinished operations explicitly unknown."""
    checks = row.get('source_checks', [])
    _require(type(checks) is list and all(type(check) is dict for check in checks),
             'saved_report_source_checks_invalid')
    result = []
    for check in checks:
        _require(type(check.get('host')) is str
                 and (check.get('status') is None or type(check.get('status')) is str)
                 and type(check.get('reason', '')) is str, 'saved_report_source_check_invalid')
        copied = deepcopy(check)
        if copied.get('status') in {None, '', 'pending', 'running', 'unknown'}:
            copied.update(status='incomplete', reason=LEASE_LOSS_REASON)
        result.append(copied)
    return result


def _navigation(row: dict[str, object], number: int) -> tuple[int, int, float, int] | None:
    """Read finite persisted navigation counters without inventing missing timings."""
    metrics = row.get('metrics', {})
    _require(type(metrics) is dict, 'saved_report_metrics_invalid')
    stages = metrics.get('stages', {})
    _require(type(stages) is dict, 'saved_report_stages_invalid')
    navigation = stages.get('navigation')
    if navigation is None:
        return None
    _require(type(navigation) is dict, 'saved_report_navigation_invalid')
    calls = navigation.get('calls')
    errors = navigation.get('errors')
    seconds = navigation.get('seconds')
    _require(
        type(calls) is int and calls >= 0
        and type(errors) is int and 0 <= errors <= calls
        and type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0,
        'saved_report_navigation_invalid',
    )
    return number, calls, float(seconds), errors


def saved_selected_photo_fields(row, job_id):
    """Keep typed, same-job photo deferrals in an interrupted report without replay or catalogue reads."""
    from .search.catalogue_observation_storage import validate_stored_attempt

    product = row.get('catalogue_product_id')
    revision = row.get('catalogue_revision')
    events = row.get('catalogue_refresh_attempts')
    if (type(product) is not str or re.fullmatch('[a-f0-9]{64}', product) is None
            or type(revision) is not int or revision <= 0 or type(events) is not list):
        return {}
    kept = []
    row_fields = {'host', 'url', 'attempted_at', 'catalogue_attempt_id', 'catalogue_attempt_revision'}
    payload_fields = {'outcome', 'reason', 'observation_id', 'source_url', 'selected_photo_deferred'}
    for event in events:
        if type(event) is not dict or set(event) != row_fields | payload_fields:
            continue
        receipt = event['selected_photo_deferred']
        if (type(receipt) is not dict or receipt.get('job_id') != job_id
                or type(event['catalogue_attempt_id']) is not int or event['catalogue_attempt_id'] <= 0
                or type(event['catalogue_attempt_revision']) is not int
                or not 0 < event['catalogue_attempt_revision'] <= revision):
            continue
        try:
            validate_stored_attempt({key: event[key] for key in payload_fields}, event)
        except (KeyError, ValueError, TypeError):
            continue
        kept.append(deepcopy(event))
    if not kept:
        return {}
    return dict(catalogue_product_id=product, catalogue_revision=revision, catalogue_refresh_attempts=kept)


def _saved_ordinary_cards(request: dict, snapshot: dict, fence: int) -> dict[int, set[tuple[str, str | None]]]:
    """Project only validated, exact card reservations for saved-only report builders."""
    pending: dict[int, set[tuple[str, str | None]]] = {}
    for item in ordinary_card_checkpoints(snapshot, request, fence):
        pending.setdefault(item['position_index'], set()).add((item['host'], item['url']))
    return pending


def build_lease_loss_reports(
    request: dict[str, object], snapshot: dict[str, object], *, fence: int | None = None,
) -> list[tuple[str, str, bytes]]:
    """Build native XLSX/ZIP for a lost-lease snapshot, preserving original row order.

    Accept only a stored research command (legacy or canonical). Each present row
    must match its original array index and position number. Missing slots remain
    visible as unknown. Ignore top-level errors, logs and arbitrary payloads;
    only typed report positions and saved source checks reach the builders.
    Raises ValueError on invalid bindings. This function grants no terminal ACK,
    current-price eligibility, catalogue access or permission to repeat work.
    """
    from .schemas import PositionIn, ResearchReportRequest
    from .search.catalogue_projection import saved_catalogue_report_scope
    from .builders.research_report_xlsx import build_research_report
    from .builders.research_package import build_research_package

    envelope = command(request)
    if envelope['kind'] == SELECTED_CARD_PHOTO:
        return _build_saved_point_reports(envelope,snapshot)
    _require(envelope['kind'] == 'research', 'saved_report_command_not_research')
    payload = envelope['payload']
    _require(type(payload.get('acquisition_mode')) is str
             and payload['acquisition_mode'] in {'catalogue_read', 'missing_data'},
             'saved_report_acquisition_mode_invalid')
    originals = payload.get('positions')
    _require(type(originals) is list and 1 <= len(originals) <= 5000,
             'saved_report_positions_invalid')
    _require(all(type(position) is dict and type(position.get('number')) is int
                 for position in originals), 'saved_report_position_invalid')
    _require(all(type(position.get('qty', 0)) in (int, float)
                 and math.isfinite(position.get('qty', 0)) for position in originals),
             'saved_report_quantity_invalid')
    positions = [PositionIn.model_validate(position) for position in originals]
    _require(type(snapshot) is dict, 'saved_report_snapshot_invalid')
    pending_cards = _saved_ordinary_cards(envelope, snapshot, fence) if fence is not None else {}
    stored_rows = snapshot.get('rows', [])
    _require(type(stored_rows) is list and len(stored_rows) <= len(positions),
             'saved_report_rows_invalid')

    rows = []
    navigation_timings = []
    retained_bytes = 0
    for index, position in enumerate(positions):
        stored = stored_rows[index] if index < len(stored_rows) else None
        data = position.model_dump(mode='json')
        data.update(
            offers=[], candidates=[], research_status='partial',
            research_reason=UNKNOWN_ROW_REASON,
            catalogue_coverage_warning=SAVED_COVERAGE_WARNING,
        )
        if stored is not None:
            _require(type(stored) is dict and type(stored.get('index')) is int
                     and stored['index'] == index and type(stored.get('number')) is int
                     and stored['number'] == position.number, 'saved_report_row_binding_invalid')
            # Bound only the selected report row, never serialize snapshot logs or
            # its raw error/provider payload into a document or diagnostic.
            report_row = bounded({key: stored[key] for key in (
                'candidates', 'offers', 'catalogue_product_id', 'source_checks', 'metrics',
            ) if key in stored})
            selected_photo = bounded(saved_selected_photo_fields(stored, snapshot.get('job_id')))
            data.update(selected_photo)
            retained_bytes += len(canonical(report_row)) + len(canonical(selected_photo))
            _require(retained_bytes <= MAX_JSON, 'saved_report_rows_too_large')
            data.update(candidates=saved_candidates(report_row),
                        source_checks=_source_checks(report_row), research_reason=LEASE_LOSS_REASON)
            timing = _navigation(report_row, position.number)
            if timing is not None:
                navigation_timings.append(timing)
        rows.append(data)

    report = ResearchReportRequest.model_validate({'positions': rows})
    options = {'interruption_reason': LEASE_LOSS_REASON}
    if navigation_timings:
        options['navigation_timings'] = navigation_timings
    with saved_catalogue_report_scope():
        workbook = build_research_report(report, saved_pending_cards=pending_cards, **options)
        # All saved-candidate image locators were cleared above, so the package
        # can safely reuse this exact workbook without any attachment lookup.
        package = build_research_package(report, standalone_workbook=workbook, **options)
    return [
        ('supplier-research-summary.xlsx',
         'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', workbook),
        ('supplier-research-package.zip', 'application/zip', package),
    ]


def _build_saved_point_reports(envelope, snapshot):
    """Render the exact acknowledged point intent without using live quotes or unavailable PNG bytes."""
    from .builders.research_package import build_research_package
    from .builders.research_report_xlsx import build_research_report
    from .schemas import PositionIn, ResearchReportRequest
    from .search.catalogue_projection import saved_catalogue_report_scope
    from .selected_card_photo_receipt import receipt_text, require_receipt

    receipt=require_receipt(envelope,snapshot,snapshot['job_id'],terminal=True)
    position=PositionIn.model_validate(envelope['payload']['positions'][0])
    reason=f'{LEASE_LOSS_REASON} Последняя сохранённая стадия: {receipt_text(receipt)}'
    row=position.model_dump(mode='json')
    row.update(offers=[],candidates=[],research_target=3,catalogue_read=True,
               research_status='partial',research_reason=reason)
    report=ResearchReportRequest.model_validate({'positions':[row]})
    with saved_catalogue_report_scope():
        workbook=build_research_report(report,interruption_reason=LEASE_LOSS_REASON)
        package=build_research_package(report,standalone_workbook=workbook,interruption_reason=LEASE_LOSS_REASON)
    return [
        ('supplier-research-summary.xlsx','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',workbook),
        ('supplier-research-package.zip','application/zip',package),
    ]
