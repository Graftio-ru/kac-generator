"""The estimator can export unresolved research without building a TKP/KAC."""
from __future__ import annotations

from io import BytesIO
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from engine.app import app


class ResearchReportTests(unittest.TestCase):
    def test_matrix_unit_review_keeps_source_price_separate_in_both_downloads(self):
        """Put the source quote beside the warning, without adding a calculated price."""
        from engine.builders.research_package import build_research_package
        from engine.builders.research_report_xlsx import build_research_report
        from engine.schemas import ResearchReportRequest
        from engine.search.catalogue_projection import saved_catalogue_report_scope

        website = 'https://supplier.test/'
        archived = dict(
            catalogue_ref={'product_id': 'a' * 64, 'observation_id': 'b' * 32},
            price_with_vat=900, listed_price_with_vat=900, unit_review_required=True,
        )
        request = ResearchReportRequest(positions=[dict(
            number=42, name='Угол с крепежом', type_mark='36043K', unit='компл.',
            offers=[dict(price_with_vat=100, url=website + 'comparable',
                         price_unit='компл.', org_name='Поставщик', inn='7707083893')],
            candidates=[
                dict(archived, url=website + 'pack', price_unit='уп', price_with_vat=0,
                     unit_review_reason='Состав упаковки не подтверждён'),
                dict(archived, url=website + 'unknown', price_unit='unknown'),
                dict(archived, url=website + 'blank', price_unit=''),
                dict(archived, url=website + 'no-price', price_unit='уп', listed_price_with_vat=None),
            ],
        )])
        with saved_catalogue_report_scope(), patch(
                'engine.search.base_db.refresh_receipt_snapshot', return_value={}):
            direct = build_research_report(request)
            packaged = build_research_package(request)
        with ZipFile(BytesIO(packaged)) as archive:
            self.assertIsNone(archive.testzip())
            archived_book = archive.read('supplier-research-summary.xlsx')
        for data in (direct, archived_book):
            workbook = load_workbook(BytesIO(data))
            self.addCleanup(workbook.close)
            sheets = workbook['Позиции × сайты']
            cards = {row[9].hyperlink.target: row for row in sheets.iter_rows(min_row=2)
                     if row[9].hyperlink}
            values = {
                'pack': ('900,00 ₽', 'уп'),
                'unknown': ('900,00 ₽', 'Не подтверждена'),
                'blank': ('900,00 ₽', 'Не указана'),
                'no-price': ('Не подтверждена', 'уп'),
            }
            for name, (amount, sale_unit) in values.items():
                with self.subTest(card=name):
                    row = cards[website + name]
                    self.assertIsNone(row[6].value)
                    self.assertEqual(row[8].value, 'Нет')
                    self.assertTrue(row[11].value.startswith('Требуется проверка единицы/комплектации\n'))
                    self.assertIn(f'Цена на сайте: {amount} · Ед. сайта: {sale_unit} · Ед. сметы: компл.', row[11].value)
                    self.assertTrue(row[11].alignment.wrap_text)
                    self.assertGreaterEqual(sheets.row_dimensions[row[0].row].height, 30)
            self.assertIn('Состав упаковки не подтверждён', cards[website + 'pack'][11].value)
            self.assertEqual(cards[website + 'comparable'][6].value, 100)
            self.assertNotIn('Требуется проверка единицы/комплектации', cards[website + 'comparable'][11].value)

    def test_matrix_unit_review_does_not_confirm_caller_supplied_raw_prices(self):
        """Unbound or unresolved catalogue references cannot assert a site price."""
        from engine.builders.research_package import build_research_package
        from engine.builders.research_report_xlsx import build_research_report
        from engine.schemas import ResearchReportRequest

        website = 'https://supplier.test/'
        caller_offer = dict(price_with_vat=900, listed_price_with_vat=12345678,
                            price_unit='уп', unit_review_required=True)
        request = ResearchReportRequest(positions=[dict(
            number=42, name='Угол с крепежом', unit='компл.', candidates=[
                dict(caller_offer, url=website + 'no-ref'),
                dict(caller_offer, url=website + 'fake-ref',
                     catalogue_ref={'product_id': 'a' * 64, 'observation_id': 'b' * 32}),
                dict(caller_offer, url=website + 'raw-only', price_with_vat=0),
            ],
        )])
        with patch('engine.search.base_db.refresh_receipt_snapshot', return_value={}):
            direct = build_research_report(request)
            packaged = build_research_package(request)
        with ZipFile(BytesIO(packaged)) as archive:
            embedded = archive.read('supplier-research-summary.xlsx')
        for data in (direct, embedded):
            workbook = load_workbook(BytesIO(data))
            self.addCleanup(workbook.close)
            cards = {row[9].hyperlink.target: row for row in workbook['Позиции × сайты'].iter_rows(min_row=2)
                     if row[9].hyperlink}
            self.assertNotIn(website + 'raw-only', cards)
            for name in ('no-ref', 'fake-ref'):
                row = cards[website + name]
                self.assertIsNone(row[6].value)
                self.assertEqual(row[8].value, 'Нет')
                self.assertIn('Цена на сайте: Не подтверждена · Ед. сайта: Не подтверждена', row[11].value)
                self.assertNotIn('12 345 678', row[11].value)

    def test_quote_only_matrix_requires_the_same_published_observation(self):
        """Keep legacy and mixed diagnostics review-only and retain existing offers."""
        url='https://supplier.test/card'
        issue=dict(code='price_on_request',reason='Техническое замечание о цене',url=url)
        observation='a'*32
        stamp=1700000000
        check=dict(status='review',code='price_on_request',host='supplier.test',
                   reason='Требуется проверка',product_presence='observed',
                   observation_id=observation,observed_at=stamp,diagnostics=[issue])
        bound=dict(issue,observation_id=observation,observed_at=stamp)

        def position(number, checks, *, offers=None):
            """Keep the supplied pricing and diagnostic combinations in separate report rows."""
            return dict(number=number,name='Изделие',type_mark='ABC123',unit='шт',qty=1,
                        source_checks=checks,diagnostics=[issue],offers=offers or [])

        positions=[
            position(1,[]),
            position(2,[check]),
            position(3,[dict(check,diagnostics=[dict(bound,observation_id='b'*32)])]),
            position(4,[dict(check,diagnostics=[bound])]),
            position(5,[dict(check,code='supplier_card_network_error',diagnostics=[bound])]),
            position(6,[check],offers=[dict(price_with_vat=555,url=url+'?variant=old',price_unit='шт')]),
        ]
        response=TestClient(app).post('/research/report',json={'positions':positions})
        self.assertEqual(response.status_code,200)
        with BytesIO(response.content) as stream:
            workbook=load_workbook(stream,read_only=True)
            try:
                rows={row[0]:row for row in workbook['Позиции × сайты'].values if row[3]=='supplier.test'}
                self.assertEqual([number for number,row in rows.items()
                                  if row[5]=='На карточке цена по запросу'],[4])
                self.assertEqual((rows[4][8],rows[4][9]),('Нет',url))
                self.assertEqual((rows[6][6],rows[6][9]),(555,url+'?variant=old'))
            finally:
                workbook.close()

    def test_normalized_metre_price_is_not_labelled_as_piece_price(self):
        response = TestClient(app).post('/research/report', json={'positions': [{
            'number': 24, 'name': 'Лоток L3000', 'unit': 'м', 'qty': 16,
            'offers': [{'price_with_vat': 1259.65, 'normalized_price_unit': 'м',
                        'price_unit': 'шт', 'listed_price_with_vat': None,
                        'url': 'https://rs24.ru/item'}]}]})
        self.assertEqual(response.status_code, 200)
        wb = load_workbook(BytesIO(response.content))
        self.assertEqual(wb['Предложения']['G2'].value, 1259.65)
        self.assertEqual(wb['Предложения']['H2'].value, 'м')
        self.assertEqual(wb['Предложения']['L2'].value, 'шт')
        self.assertIsNone(wb['Предложения']['M2'].value)

    def test_coverage_counts_all_candidates_beyond_selected_top_three(self):
        candidates = [{'price_with_vat': 100 + i, 'inn': str(i + 1),
                       'url': f'https://s{i}.ru/item'} for i in range(5)]
        response = TestClient(app).post('/research/report', json={'positions': [{
            'number': 1, 'name': 'Лоток', 'unit': 'м', 'qty': 1,
            'research_status': 'complete', 'offers': candidates[-3:],
            'candidates': candidates}]})
        self.assertEqual(response.status_code, 200)
        wb = load_workbook(BytesIO(response.content))
        self.assertEqual(wb['Позиции']['M2'].value, 5)
        self.assertEqual(wb['Позиции']['N2'].value, 3)
        self.assertEqual(wb['Позиции']['O2'].value, 'Широкое (5 и более)')
        self.assertEqual(wb['Предложения'].max_row, 6)

    def test_export_keeps_all_statuses_prices_links_and_rejection_reasons(self) -> None:
        payload = {"object_name": "ЭЗС А24", "positions": [
            {"number": 1, "name": "=1+1", "type_mark": "35266", "unit": "м",
             "qty": 14, "research_status": "complete", "research_target": 5,
             "offers": [{"price_with_vat": 3458, "org_name": "=HYPERLINK(\"evil\")",
                         "product_title": "Лоток ДКС", "price_unit": "м",
                         "url": "https://www.xcom-shop.ru/dkc_35266_337938.html"}]},
            {"number": 2, "name": "Перегородка", "unit": "м", "qty": 3,
             "research_status": "partial", "research_target": 5,
             "research_reason": "Найдено меньше пяти источников",
             "offers": [{"price_with_vat": 100, "url": "https://shop.example/item"}],
             "diagnostics": [{"code": "out_of_stock", "reason": "Нет в наличии",
                              "observed_article": "SSC90500K",
                              "url": "https://www.xcom-shop.ru/dkc_ssc90500k_822805.html"}]},
            {"number": 3, "name": "Болт", "unit": "шт", "qty": 1,
             "research_status": "failed", "research_reason": "Цены не найдены",
             "needs_review": True, "review_issue": "Артикул закрыт штампом",
             "diagnostics": [{"code": "captcha", "reason": "Требуется проверка"}]},
            {"number": 4, "name": "Графтио", "unit": "компл.", "qty": 1,
             "is_unique": True, "research_status": "skipped",
             "research_reason": "Поиск поставщиков не нужен"},
        ]}
        response = TestClient(app).post("/research/report", json=payload)
        self.assertEqual(200, response.status_code)
        self.assertIn("spreadsheetml", response.headers["content-type"])
        wb = load_workbook(BytesIO(response.content))
        self.assertEqual(["Позиции", "Предложения", "Позиции × сайты", "Причины отклонения"], wb.sheetnames)
        positions = wb["Позиции"]
        self.assertEqual(5, positions.max_row)
        self.assertEqual([1, 2, 3, 4], [positions.cell(r, 1).value for r in range(2, 6)])
        self.assertEqual("Нет допустимых предложений", positions["F4"].value)
        self.assertEqual("Цены не найдены", positions["I4"].value)
        self.assertEqual("Артикул закрыт штампом", positions["K4"].value)
        self.assertEqual("Поиск пропущен", positions["F5"].value)
        self.assertEqual("=1+1", positions["B2"].value)
        self.assertEqual("s", positions["B2"].data_type)
        offers = wb["Предложения"]
        self.assertEqual(3, offers.max_row)
        self.assertEqual(3458, offers["G2"].value)
        self.assertEqual("https://www.xcom-shop.ru/dkc_35266_337938.html",
                         offers["I2"].hyperlink.target)
        self.assertEqual("s", offers["B2"].data_type)
        issues = wb["Причины отклонения"]
        self.assertEqual("out_of_stock", issues["B2"].value)
        self.assertEqual("SSC90500K", issues["C2"].value)
        self.assertEqual("captcha", issues["B3"].value)

    def test_export_requires_at_least_one_position(self) -> None:
        response = TestClient(app).post("/research/report", json={"positions": []})
        self.assertEqual(422, response.status_code)
