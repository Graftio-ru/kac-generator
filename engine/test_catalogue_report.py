import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
import uuid
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import load_workbook

from .models import SpecPosition
from .schemas import ResearchReportRequest
from .builders.research_report_xlsx import build_research_report, _checked_date
from .search.catalogue import CatalogueStore, ProductIdentity, SourceObservation, ImageEvidence
from .search.catalogue_projection import project_product, catalogue_scope


class CatalogueReportTests(unittest.TestCase):
    def test_pack_price_date_and_matrix_use_original_catalogue_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CatalogueStore(Path(directory)/'catalogue.sqlite3')
            identity = ProductIdentity('model', 'ABC123', '', 'Изделие')
            position = SpecPosition(number=1, name='Изделие', type_mark='ABC123', unit='шт', qty=10)
            store.acquire_unknown(identity, ['shop.test'], owner='fixture')
            oid, stamp = uuid.uuid4().hex, time.time()-86400
            url = 'https://shop.test/card?id=7'
            text = 'Изделие ABC123\nЦена 500 руб.\nза упаковку\nВ 1 упаковке 5 шт\nс НДС'
            source = SourceObservation(oid, identity, 'shop.test', url, url, stamp,
                'supplier_rendered', 'Изделие ABC123', 'ABC123', text,
                hashlib.sha256(text.encode()).hexdigest(), 500, 'RUB', 'included',
                'уп', None, 5, '', 'unknown', 'observed', 'Сбербанк', '7707083893',
                ImageEvidence(oid, url, stamp, 'missing', error='fixture image unavailable'), 'catalogue-v1')
            store.append_observation(identity.key, source, coverage_status='found')
            attempted = time.time()-5
            store.record_refresh_attempt(identity.key, 'shop.test', url,
                attempted_at=attempted, outcome='network_error', reason='ReadTimeout')
            snapshot = store.lookup(identity)
            result = project_product(store, identity, position, snapshot=snapshot)
            self.assertEqual(len(result.offers), 1)
            offer = result.offers[0]
            data = dict(offer.model_dump(), org_name=offer.requisites.name, inn=offer.requisites.inn,
                        screenshot_product=offer.screenshot_product or '',
                        screenshot_requisites=offer.screenshot_requisites or '')
            request = ResearchReportRequest(positions=[dict(position.model_dump(),
                offers=[data], candidates=[data], research_status='partial',
                catalogue_refresh_attempts=snapshot['refresh_attempts'],
                source_checks=[dict(host='shop.test', **snapshot['coverage']['shop.test'])])])
            with catalogue_scope(store, snapshot=snapshot), \
                 patch('engine.search.base_db.refresh_receipt_snapshot', side_effect=AssertionError('legacy overlay')):
                workbook = load_workbook(BytesIO(build_research_report(request)))
            sheet = workbook['Предложения']
            self.assertEqual(sheet['G2'].value, 100)
            self.assertEqual(sheet['M2'].value, 500)
            self.assertEqual(sheet['S2'].value, 5)
            self.assertEqual(sheet['Y2'].value, _checked_date(stamp))
            self.assertIn('500.0 / 5.0', sheet['U2'].value)
            self.assertEqual(sheet['Y1'].value, 'Дата цены (UTC)')
            self.assertEqual(sheet['G1'].value, 'Цена, ₽')
            self.assertEqual(sheet['Z2'].value, 'С НДС')
            self.assertEqual(offer.source_quote_evidence, {})
            matrix = workbook['Позиции × сайты']
            row = next(r for r in range(2, matrix.max_row+1) if matrix.cell(r, 4).value == 'shop.test')
            self.assertEqual(matrix.cell(row, 7).value, 100)
            self.assertEqual(matrix.cell(row, 14).value, _checked_date(stamp))
            self.assertEqual(matrix.cell(row, 21).value, _checked_date(stamp))
            self.assertEqual(matrix.cell(row, 22).value, _checked_date(attempted))
            self.assertIn('ReadTimeout', matrix.cell(row, 12).value)
            self.assertIn('network_error', matrix.cell(row, 23).value)

            # A different card on this supplier may be protected even while
            # this dated offer remains usable. Keep that warning in the matrix.
            request.positions[0].source_checks = [dict(host='shop.test',
                status='review', reason='KillBot: другая карточка недоступна',
                failure_code='killbot', observed_at=stamp)]
            with catalogue_scope(store, snapshot=snapshot):
                warning_book = load_workbook(BytesIO(build_research_report(request)))
            warning_matrix = warning_book['Позиции × сайты']
            warning_row = next(r for r in range(2, warning_matrix.max_row+1)
                               if warning_matrix.cell(r, 4).value == 'shop.test')
            self.assertEqual(warning_matrix.cell(warning_row, 7).value, 100)
            self.assertEqual(warning_matrix.cell(warning_row, 6).value, 'Цена найдена')
            self.assertIn('KillBot', warning_matrix.cell(warning_row, 12).value)
            self.assertEqual(warning_matrix.cell(warning_row, 17).value, 'killbot')

            # Tax uncertainty is a source fact, not proof of tax inclusion.
            from dataclasses import replace
            unknown_id = uuid.uuid4().hex
            unknown_text = text.replace('\nс НДС', '')
            unknown = replace(source, observation_id=unknown_id,
                observed_at=stamp+1, vat='unknown', source_text=unknown_text,
                source_sha256=hashlib.sha256(unknown_text.encode()).hexdigest(),
                image=ImageEvidence(unknown_id, url, stamp+1, 'missing',
                                    error='fixture image unavailable'))
            store.append_observation(identity.key, unknown, coverage_status='found')
            current = store.lookup(identity)
            projected = project_product(store, identity, position, snapshot=current)
            candidate = projected.all_offers[0]
            unknown_data = dict(candidate.model_dump(),
                org_name=candidate.requisites.name, inn=candidate.requisites.inn,
                screenshot_product=candidate.screenshot_product or '',
                screenshot_requisites=candidate.screenshot_requisites or '')
            unknown_request = ResearchReportRequest(positions=[dict(position.model_dump(),
                offers=[unknown_data], candidates=[unknown_data])])
            with catalogue_scope(store, snapshot=current):
                unknown_book = load_workbook(BytesIO(build_research_report(unknown_request)))
            self.assertEqual(unknown_book['Предложения']['G2'].value, 100)
            self.assertEqual(unknown_book['Предложения']['M2'].value, 500)
            self.assertIn('НДС не подтверждён', unknown_book['Предложения']['Z2'].value)
            unknown_matrix = unknown_book['Позиции × сайты']
            unknown_row = next(r for r in range(2, unknown_matrix.max_row+1)
                               if unknown_matrix.cell(r, 4).value == 'shop.test')
            self.assertIn('НДС не подтверждён', unknown_matrix.cell(unknown_row, 24).value)

    def test_unknown_date_is_explicit_not_today(self):
        self.assertEqual(_checked_date(None), 'Дата не сохранена')
        self.assertEqual(_checked_date(1000), '1970-01-01 00:16:40 UTC')

    def test_partial_reports_do_not_date_an_unchecked_supplier(self):
        """Report confirmed check dates and saved price dates independently."""
        from .app import _catalogue_discovery_diagnostic_fields, _catalogue_source_checks
        from .builders.research_package import build_research_package
        from .runner_saved_reports import saved_candidates
        from .search.catalogue_projection import saved_catalogue_report_scope
        from .search.source_checks import source_checks
        from .search.supplier_health_store import Admission

        stamp = 1700000000
        hosts = [
            'unchecked.test', 'empty.test', 'unattempted.test',
            'cooldown.test', 'old-deferred.test', 'failed-refresh.test',
        ]
        cooldown = Admission(
            host='cooldown.test', allowed=False, state='cooldown',
            reason_code='supplier_cooldown', checked_at=stamp + 10,
            decided_at=stamp + 20, retry_at=stamp + 30,
        )
        old_cooldown = Admission(
            host='old-deferred.test', allowed=False, state='cooldown',
            reason_code='supplier_cooldown', checked_at=stamp + 12,
            decided_at=stamp + 20, retry_at=stamp + 30,
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'catalogue.sqlite3'
            store = CatalogueStore(path)
            checked = ProductIdentity('model', 'ABC123', '', 'Изделие')
            unchecked = ProductIdentity('model', 'DEF456', '', 'Другое изделие')
            configured = [host for host in hosts if host != 'unattempted.test']
            checked_lease = store.acquire_unknown(checked, configured, owner='fixture')
            unchecked_lease = store.acquire_unknown(unchecked, configured, owner='fixture')
            self.assertTrue(store.publish_coverage(
                checked.key, 'empty.test', status='no_match', observed_at=stamp + 1,
                acquisition=checked_lease,
            ))
            self.assertTrue(store.publish_coverage(
                checked.key, 'cooldown.test', status='no_match', observed_at=stamp + 2,
                acquisition=checked_lease,
            ))
            failed_host = 'failed-refresh.test'
            self.assertTrue(store.publish_coverage(
                checked.key, failed_host, status='no_match', observed_at=stamp + 7,
                acquisition=checked_lease,
            ))
            failed_refresh = _catalogue_discovery_diagnostic_fields(
                store.read_coverage(checked.key, failed_host),
                dict(observed_at=stamp + 8, diagnostics=[dict(code='search_error', reason='Query failed')]),
            )
            self.assertEqual((failed_refresh['status'], failed_refresh['observed_at']), ('error', stamp + 8))
            self.assertTrue(store.publish_coverage(
                checked.key, failed_host, acquisition=checked_lease, **failed_refresh,
            ))
            self.assertTrue(store.publish_coverage(
                unchecked.key, 'cooldown.test', status='unknown', observed_at=stamp + 3,
                acquisition=unchecked_lease,
            ))
            self.assertTrue(store.publish_coverage(
                unchecked.key, 'unchecked.test', status='unknown', observed_at=stamp,
                acquisition=unchecked_lease,
            ))
            for identity, lease, observed in [(checked, checked_lease, stamp + 2),
                                              (unchecked, unchecked_lease, stamp + 3)]:
                # The same host-wide denial follows different product evidence.
                for decided_at in [stamp + 19, stamp + 20]:
                    self.assertTrue(store.publish_coverage(
                        identity.key, 'cooldown.test', status='deferred', observed_at=observed,
                        deferred_check=dict(cooldown.pair_check(), deferred_at=decided_at),
                        acquisition=lease,
                    ))
            self.assertTrue(store.publish_coverage(
                checked.key, 'old-deferred.test', status='deferred', observed_at=stamp + 4,
                deferred_check=old_cooldown.pair_check(), acquisition=checked_lease,
            ))
            reopened = CatalogueStore(path)
            checks = _catalogue_source_checks(reopened.lookup(checked), hosts)
            unchecked_checks = _catalogue_source_checks(reopened.lookup(unchecked), hosts)

        # A legacy attempt can carry a start/diagnostic timestamp under several statuses.
        started = source_checks(
            ['unchecked.test'], {'unchecked.test': dict(queries=1, checked_at=stamp)},
            {'status': 'partial'}, stopped=True,
        )
        self.assertEqual((started[0]['status'], started[0]['checked_at']), ('incomplete', stamp))
        legacy_checks = started + [
            dict(host='empty.test', status='pending', checked_at=stamp),
            dict(host='unattempted.test', status='skipped', checked_at=stamp),
            dict(host='cooldown.test', status='error', observed_at=stamp, checked_at=stamp),
            dict(host='old-deferred.test', status='review', observed_at=stamp),
        ]
        row = dict(number=9, name='Изделие', type_mark='ABC123', unit='шт', qty=1,
                   research_status='partial', catalogue_product_id=checked.key, source_checks=checks)
        priced_row = dict(row, number=10, name='Другое изделие', type_mark='DEF456',
                          catalogue_product_id=unchecked.key, source_checks=unchecked_checks)
        price = dict(price_with_vat=500, listed_price_with_vat=500, price_unit='уп',
                     url='https://unchecked.test/card', catalogue_observed_at=stamp - 1,
                     catalogue_ref=dict(product_id=unchecked.key, observation_id='2' * 32))
        priced_row['candidates'] = saved_candidates(dict(priced_row, candidates=[price]))
        legacy_row = dict(row, number=11, catalogue_product_id='', source_checks=legacy_checks)
        legacy_empty = source_checks(
            ['empty.test', 'failed-refresh.test'],
            {
                'empty.test': dict(queries=1, checked_at=stamp + 6, empty_search_queries=1,
                                   empty_search_observed_at=stamp + 5),
                'failed-refresh.test': dict(queries=1, individual_queries=1, individual_success=True,
                                            individual_window='below_limit', checked_at=stamp + 9),
            },
            {'status': 'partial'}, terminal=True,
        )
        self.assertEqual(
            (legacy_empty[1]['status'], legacy_empty[1]['discovery_complete'], legacy_empty[1]['coverage_obligation']),
            ('no_match', True, 'individual_confirmed'),
        )
        legacy_empty_row = dict(legacy_row, number=12, source_checks=legacy_empty)
        request = ResearchReportRequest(positions=[row, priced_row, legacy_row, legacy_empty_row])
        options = dict(interruption_reason='Лимит времени сбора исчерпан')
        with saved_catalogue_report_scope(), patch('engine.search.whitelist.whitelist_hosts', return_value=hosts):
            standalone = build_research_report(request, **options)
            packaged = build_research_package(request, **options)

        with ZipFile(BytesIO(packaged)) as archive:
            embedded = archive.read('supplier-research-summary.xlsx')
        for variant, data in [('XLSX', standalone), ('ZIP', embedded)]:
            with self.subTest(variant=variant):
                book = load_workbook(BytesIO(data))
                try:
                    matrix = book['Позиции × сайты']
                    columns = ['N', 'O', 'P', 'U']
                    by_position_host = {
                        (matrix[f'A{index}'].value, matrix[f'D{index}'].value):
                            [matrix[f'{column}{index}'].value for column in columns]
                        for index in range(2, matrix.max_row + 1)
                    }
                    expected_dates = {
                        9: [None, _checked_date(stamp + 1), None, _checked_date(stamp + 2), None,
                            _checked_date(stamp + 7)],
                        10: [None] * len(hosts),
                        11: [None] * len(hosts),
                        12: [None, _checked_date(stamp + 5), None, None, None, _checked_date(stamp + 9)],
                    }
                    for number, dates in expected_dates.items():
                        with self.subTest(position=number):
                            self.assertEqual([by_position_host[number, host][0] for host in hosts], dates)
                    for number in [9, 10]:
                        self.assertEqual(by_position_host[number, 'cooldown.test'][1:3],
                                         [_checked_date(stamp + 20), _checked_date(stamp + 30)])
                    self.assertEqual(by_position_host[9, 'old-deferred.test'][1:3],
                                     [_checked_date(stamp + 20), _checked_date(stamp + 30)])
                    self.assertEqual(by_position_host[10, 'unchecked.test'][3], _checked_date(stamp - 1))
                    offers = book['Предложения']
                    self.assertEqual((offers['L2'].value, offers['M2'].value, offers['Q2'].value,
                                      offers['Y2'].value), ('уп', 500, 'Нет', _checked_date(stamp - 1)))
                finally:
                    book.close()
        self.assertEqual(request.positions[1].source_checks[0]['observed_at'], stamp)

    def test_publish_refuses_corrupt_prior_search_without_changing_revision(self):
        """A routine update cannot carry forward or silently repair corrupt provenance."""
        from contextlib import closing

        from .search.catalogue import CatalogueStoreError

        stamp = 1700000000
        host = 'supplier.test'
        identity = ProductIdentity('model', 'ABC123', '', 'Изделие')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'catalogue.sqlite3'
            store = CatalogueStore(path)
            lease = store.acquire_unknown(identity, [host], owner='fixture')
            self.assertTrue(store.publish_coverage(
                identity.key, host, status='deferred', observed_at=stamp, acquisition=lease,
            ))
            with closing(sqlite3.connect(path)) as db:
                row_query = 'SELECT payload FROM coverage WHERE product_id=? AND host=?'
                pair = (identity.key, host)
                payload = json.loads(db.execute(row_query, pair).fetchone()[0])
                corrupt = json.dumps(dict(payload, prior_no_match_at=stamp + 1))
                with db:
                    db.execute('UPDATE coverage SET payload=? WHERE product_id=? AND host=?',
                               (corrupt, *pair))
                revision_query = 'SELECT revision FROM meta WHERE id=1'
                revision = db.execute(revision_query).fetchone()[0]

                with self.assertRaisesRegex(CatalogueStoreError, 'prior empty search is corrupt'):
                    store.publish_coverage(
                        identity.key, host, status='deferred', observed_at=stamp + 2, acquisition=lease,
                    )

                self.assertEqual(db.execute(row_query, pair).fetchone()[0], corrupt)
                self.assertEqual(db.execute(revision_query).fetchone()[0], revision)

    def test_own_equipment_has_one_no_search_row_not_supplier_frontier(self):
        request = ResearchReportRequest(positions=[dict(number=1,
            name='Зарядная станция Графтио', type_mark='PEVC2201(E)',
            unit='компл', qty=18, research_status='skipped',
            source_evidence={'reader': 'native_pdf', 'cells': {
                'number': '1', 'name': 'Зарядная станция Графтио',
                'maker': 'Графтио', 'model': 'PEVC2201(E)', 'article': ''}})])
        with patch('engine.search.whitelist.whitelist_hosts',
                   return_value=[f'supplier{i}.test' for i in range(36)]), \
             patch('engine.search.whitelist.fallback_hosts', return_value=[]), \
             patch('engine.search.base_db.refresh_receipt_snapshot',
                   side_effect=AssertionError('No legacy catalogue calls')):
            book = load_workbook(BytesIO(build_research_report(request)))
        matrix = book['Позиции × сайты']
        self.assertEqual(matrix.max_row, 2)
        self.assertEqual(matrix['E2'].value, 'Поиск не нужен')
        self.assertEqual(matrix['F2'].value, 'Поиск не нужен')
        self.assertIsNone(matrix['G2'].value)
        self.assertIn('цена графтио не предоставлена', matrix['L2'].value.lower())

    def test_report_coverage_retains_full_native_position_identity_context(self):
        from .builders import research_report_xlsx as builder
        from .coverage import annotate_coverage
        from .search.catalogue import identity_for_position
        evidence={'reader':'native_pdf','source_hash':'a'*64,'source_index':0,
                  'cells':{'article':'36785KZL','model':'','maker':'DKC'}}
        request=ResearchReportRequest(positions=[dict(number=55,name='Угол в комплекте',
            type_mark='36785KZL',unit='компл.',qty=2,discipline='ЭМ',
            source_evidence=evidence,research_status='partial')])
        received=[]
        def coverage(row):
            received.append(dict(row));return annotate_coverage(row)
        with patch.object(builder,'annotate_coverage',side_effect=coverage):
            book=load_workbook(BytesIO(builder.build_research_report(request)))
        self.assertEqual(len(received),1)
        self.assertEqual(received[0]['number'],55)
        self.assertEqual(received[0]['qty'],2)
        self.assertEqual(received[0]['source_evidence'],request.positions[0].source_evidence)
        self.assertEqual(identity_for_position(received[0]),identity_for_position(request.positions[0]))
        self.assertEqual(received[0]['candidates'],[])
        self.assertNotIn('offers',received[0])
        self.assertEqual(book['Позиции']['M2'].value,0)
