"""Stored-only lease-loss report boundaries; native workbooks, no financial admission."""
from copy import deepcopy
from io import BytesIO
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import load_workbook

from .runner_saved_reports import build_lease_loss_reports, saved_candidates


class SavedLeaseLossReportsTests(unittest.TestCase):
    """Preserve original rows/raw evidence while refusing malformed source bindings."""

    def request(self):
        """Supply three synthetic original positions, including a final missing row."""
        return {'acquisition_mode': 'missing_data', 'positions': [
            {'number': number, 'name': 'Fixture ' + str(number), 'type_mark': 'ABC123',
             'unit': 'м', 'qty': 2, 'offers': []}
            for number in (12, 23, 5)
        ]}

    def row(self):
        """Supply a positive retained raw quote with a bound catalogue observation."""
        product = 'a' * 64
        offer = {
            'catalogue_ref': {'product_id': product, 'observation_id': 'b' * 32},
            'listed_price_with_vat': 150.0, 'price_with_vat': 75.0,
            'url': 'https://one.test/card', 'product_title': 'Fixture ABC123',
            'price_unit': 'м', 'normalized_price_unit': 'м',
            'catalogue_observed_at': 1700000000.0, 'catalogue_source_sha256': 'c' * 64,
            'org_name': 'Fixture seller', 'unit_review_required': False,
            'screenshot_product': '/forbidden/photo.png',
            'screenshot_context': '/forbidden/context.png',
            'screenshot_requisites': '/forbidden/requisites.png',
            'estimator_approval_ref': {'private': 'not authority'},
        }
        return {'index': 0, 'number': 12, 'catalogue_product_id': product,
                'status': 'complete', 'candidates': [offer], 'offers': [deepcopy(offer)],
                'source_checks': [{'host': 'one.test', 'status': 'running'}],
                'metrics': {'stages': {'navigation': {'calls': 2, 'errors': 1, 'seconds': 1.5}}}}

    def test_raw_candidates_deduplicate_without_mutating_snapshot(self):
        """Use listed raw amount, not converted price, and remove approval/image authority."""
        row = self.row()
        before = deepcopy(row)
        result = saved_candidates(row)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['price_with_vat'], 150.0)
        self.assertEqual(result[0]['listed_price_with_vat'], 150.0)
        self.assertEqual(result[0]['normalized_price_unit'], '')
        self.assertTrue(result[0]['unit_review_required'])
        self.assertEqual(result[0]['estimator_approval_ref'], {})
        self.assertFalse(result[0]['screenshot_product'])
        self.assertFalse(result[0]['screenshot_context'])
        self.assertFalse(result[0]['screenshot_requisites'])
        result[0]['catalogue_ref']['observation_id'] = 'd' * 32
        self.assertEqual(row, before)

    def test_unbound_nonpositive_and_nonfinite_prices_are_not_promoted(self):
        """A source-less or invalid amount cannot become a saved candidate."""
        row = self.row()
        row['offers'] = []
        original = row['candidates'][0]
        row['candidates'] = [dict(original, listed_price_with_vat=value)
                             for value in (0, -1, float('nan'), float('inf'), True)]
        row['candidates'].append(dict(original, catalogue_ref={}))
        self.assertEqual(saved_candidates(row), [])
        with self.assertRaises(ValueError):
            saved_candidates(dict(row, offers=None))

    def test_native_workbooks_keep_order_unknown_rows_and_raw_fields(self):
        """Build both downloads without catalogue fallback, image reads or payload dumps."""
        from .search import base_db, catalogue_projection
        from .search.catalogue_images import CatalogueImageStore
        from .builders import research_package

        snapshot = {'rows': [self.row(), None], 'status': 'running',
                    'error': 'SECRET_PAYLOAD_SENTINEL', 'log': ['SECRET_PAYLOAD_SENTINEL']}
        before = deepcopy(snapshot)
        with patch.object(base_db, 'refresh_receipt_snapshot', side_effect=AssertionError('NO_BASE_READ')), \
             patch.object(base_db, 'project_refresh_offers', side_effect=AssertionError('NO_BASE_READ')), \
             patch.object(CatalogueImageStore, '__init__', side_effect=AssertionError('NO_IMAGE_STORE')), \
             patch.object(research_package, '_screenshot', wraps=research_package._screenshot) as screenshot:
            artifacts = build_lease_loss_reports(self.request(), snapshot)
        self.assertEqual(snapshot, before)
        self.assertTrue(all(not call.args[0] for call in screenshot.call_args_list))
        self.assertFalse(catalogue_projection.saved_catalogue_report())
        files = {name: raw for name, _, raw in artifacts}
        self.assertEqual(set(files), {'supplier-research-summary.xlsx', 'supplier-research-package.zip'})
        with ZipFile(BytesIO(files['supplier-research-package.zip'])) as package:
            self.assertIsNone(package.testzip())
            self.assertEqual(set(package.namelist()), {'supplier-research-summary.xlsx', 'README.txt'})
            packed = package.read('supplier-research-summary.xlsx')
        self.assertEqual(packed, files['supplier-research-summary.xlsx'])
        for raw in (files['supplier-research-summary.xlsx'], packed):
            book = load_workbook(BytesIO(raw), read_only=True)
            self.assertEqual([row[0] for row in book['Позиции'].iter_rows(min_row=2, values_only=True)], [12, 23, 5])
            self.assertIn('неизвестен', book['Состояние сбора']['B2'].value)
            self.assertIn('отсутствует', book['Позиции']['I3'].value)
            self.assertIn('отсутствует', book['Позиции']['I4'].value)
            self.assertEqual(book['Предложения']['M2'].value, 150)
            self.assertEqual(book['Время открытия карточек']['B2'].value, 2)
            self.assertEqual(book['Время открытия карточек']['C2'].value, 1.5)
            self.assertEqual(book['Время открытия карточек']['D2'].value, 1)
            book.close()
            with ZipFile(BytesIO(raw)) as workbook:
                self.assertFalse(any(b'SECRET_PAYLOAD_SENTINEL' in workbook.read(name)
                                     for name in workbook.namelist()))

    def test_canonical_research_command_uses_same_interface(self):
        """A stored version1 research envelope is accepted without changing row scope."""
        canonical = {'version': 1, 'kind': 'research', 'payload': self.request()}
        artifacts = build_lease_loss_reports(canonical, {'rows': []})
        self.assertEqual(len(artifacts), 2)

    def test_row_index_number_extra_rows_and_metrics_are_validated(self):
        """Reject mismatched bindings and malformed timing instead of reporting success."""
        for changed in ({'index': 1}, {'index': False}, {'number': 23},
                        {'metrics': {'stages': {'navigation': {'calls': 1, 'errors': 2, 'seconds': 1}}}}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                build_lease_loss_reports(self.request(), {'rows': [dict(self.row(), **changed)]})
        with self.assertRaises(ValueError):
            build_lease_loss_reports(self.request(), {'rows': [None] * 4})

    def test_wrong_command_or_snapshot_shape_is_not_an_empty_success(self):
        """Only persisted research requests and row lists reach the report builders."""
        for snapshot in (None, [], {'rows': {}}, {'rows': ['bad']}):
            with self.subTest(snapshot=snapshot), self.assertRaises(ValueError):
                build_lease_loss_reports(self.request(), snapshot)
        for mode in ('unknown', []):
            with self.assertRaises(ValueError):
                build_lease_loss_reports(dict(self.request(), acquisition_mode=mode), {})
        with self.assertRaises(ValueError):
            build_lease_loss_reports(self.request(), {'rows': [dict(self.row(), source_checks=[{'host': 'one.test', 'status': []}])]})


if __name__ == '__main__':
    unittest.main()
