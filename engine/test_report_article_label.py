"""Report article comparison without promoting saved raw catalogue prices."""
from io import BytesIO
import unittest
from zipfile import ZipFile

from openpyxl import load_workbook

from .builders.research_package import build_research_package
from .builders.research_report_xlsx import build_research_report
from .runner_executor import _saved_catalogue_candidates
from .schemas import ResearchReportRequest
from .search.catalogue_projection import saved_catalogue_report_scope


class ReportArticleLabelTests(unittest.TestCase):
    def test_saved_books_distinguish_matching_missing_conflicting_and_alternative_articles(self):
        """Write both workbook variants with the native article and preserved source amounts."""
        product_id = '1' * 64
        name = 'Угол лотка с крепежом'
        candidates = [
            dict(page_article=article, price_with_vat=amount, listed_price_with_vat=amount,
                 price_unit='шт', url=f'https://supplier.test/{index}',
                 catalogue_ref=dict(product_id=product_id, observation_id=f'{index:032x}'))
            for index, (article, amount) in enumerate([
                ('36785KZL', 6982.78), ('36785K', 3166.77), ('', 123), ('ALT55', 321),
            ], 1)
        ]
        row = dict(number=55, name=name, type_mark='36785KZL', qty=2, unit='компл.',
                   alternative_articles=['ALT55'], catalogue_product_id=product_id,
                   source_evidence=dict(reader='native_pdf',
                                        cells=dict(name=name, model='', article='36785KZL', maker='DKC')),
                   candidates=candidates, research_status='partial')
        row['candidates'] = _saved_catalogue_candidates(row)
        request = ResearchReportRequest.model_validate({'positions': [row]})
        with saved_catalogue_report_scope():
            standalone = build_research_report(request, interruption_reason='research_time_reserved')
            package = build_research_package(request, interruption_reason='research_time_reserved')
        with ZipFile(BytesIO(package)) as archive:
            self.assertIsNone(archive.testzip())
            packed = archive.read('supplier-research-summary.xlsx')
        for raw in (standalone, packed):
            book = load_workbook(BytesIO(raw), read_only=True, data_only=True)
            try:
                rows = list(book['Предложения'].values)[1:]
                by_article = {r[5]: (r[10], r[12], r[16]) for r in rows}
                self.assertEqual(by_article, {
                    '36785KZL': ('Сверена', 6982.78, 'Нет'),
                    '36785K': ('Не совпадает', 3166.77, 'Нет'),
                    None: ('Нужна сверка', 123, 'Нет'),
                    'ALT55': ('Нужна сверка', 321, 'Нет'),
                })
            finally:
                book.close()
