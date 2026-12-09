import unittest
from unittest.mock import MagicMock, patch, sentinel

from jlc_agent import rfq_stock
from jlc_agent.app import JlcError
from jlc_agent.rfq_stock import read_stock, read_stock_batch


class ReadStockTests(unittest.TestCase):
    def setUp(self):
        inventory = patch('jlc_agent.account.inventory')
        self.inventory = inventory.start()
        self.addCleanup(inventory.stop)

    def assert_stock(self, status, private=None, overseas=None, post=None, code='C42'):
        self.assertEqual(read_stock(sentinel.session, code), {
            'code': code,
            'status': status,
            'privateStockCount': private,
            'overseasStockCount': overseas,
            'postStockCount': post,
        })

    def test_preserves_pool_zeroes_without_leaking_metadata(self):
        self.inventory.return_value = [{
            'code': 'C42', 'model': 'account metadata', 'in_stock': 200,
            'row': {'privateStockCount': 0, 'overseasStockCount': 53,
                    'postStockCount': 0, 'customerId': 'secret'},
        }]
        self.assert_stock('observed', 0, 53, 0)
        self.inventory.assert_called_once_with(sentinel.session, search='C42')

    def test_missing_and_non_exact_matches(self):
        self.inventory.return_value = []
        self.assert_stock('missing')
        self.inventory.return_value = [
            {'code': code, 'row': {'privateStockCount': 100}}
            for code in ('C420', 'C042', 'c42', 'C42 ', 'XC42')
        ]
        self.assert_stock('missing')
        self.inventory.return_value.append({'code': 'C42', 'row': {'privateStockCount': 4}})
        self.assert_stock('observed', private=4)

    def test_duplicate_exact_rows_are_ambiguous_even_if_identical(self):
        self.inventory.return_value = [{'code': 'C42', 'row': {'privateStockCount': 0}}] * 2
        self.assert_stock('ambiguous')

    def test_observed_allows_null_and_absent_individual_pools(self):
        self.inventory.return_value = [{
            'code': 'C42', 'row': {'privateStockCount': None, 'overseasStockCount': 53},
        }]
        self.assert_stock('observed', overseas=53)
        self.inventory.return_value = [{'code': 'C42', 'row': {'privateStockCount': None}}]
        self.assert_stock('observed')

    def test_raw_row_missing_or_invalid(self):
        for raw in ({}, {'row': None}, {'row': [0, 53, 0]}, {'row': {'stockNumber': 53}}):
            with self.subTest(raw=raw):
                self.inventory.return_value = [{'code': 'C42', 'in_stock': 53, **raw}]
                self.assert_stock('invalid')

    def test_malformed_count_invalidates_whole_observation(self):
        for count in (-1, 3.0, 2.5, True, False, '53', '-1', '', {}, []):
            with self.subTest(count=count):
                self.inventory.return_value = [{
                    'code': 'C42', 'row': {'privateStockCount': 0, 'postStockCount': count},
                }]
                self.assert_stock('invalid')

    def test_invalid_code_does_not_query_inventory(self):
        for code in ('', 'C', 'c42', 'C42\n', 'C٤٢', 'C' + '1' * 52):
            with self.subTest(code=code):
                self.assert_stock('invalid', code=code)
        self.inventory.assert_not_called()


class ReadStockBatchTests(unittest.TestCase):
    def _make_session(self, customer_values):
        values = iter(customer_values)
        session = MagicMock()
        session.target = {'id': 'tab-1', 'webSocketDebuggerUrl': 'ws://fake'}
        session.cdp = MagicMock()
        session.cdp.send.side_effect = lambda method, params: {
            'cookies': [{'name': 'jlc_session_customer_code', 'value': next(values)}],
        }
        session.__enter__.return_value = session
        return session

    def test_batch_preserves_pools_and_account_fingerprint(self):
        session = self._make_session(['acct-1'] * 3)
        rows_by_code = {
            'C10': [{'code': 'C10', 'row': {'privateStockCount': 0, 'overseasStockCount': 5, 'postStockCount': None}}],
            'C20': [],
        }
        with patch.object(rfq_stock, 'Session', return_value=session) as session_cls, \
                patch('jlc_agent.account.inventory', side_effect=lambda s, search='': rows_by_code[search]):
            result = read_stock_batch(['C10', 'C20'])
        session_cls.assert_called_once()
        self.assertEqual(set(result), {'account_fingerprint', 'observed_at_utc', 'stock'})
        self.assertRegex(result['account_fingerprint'], r'^[0-9a-f]{64}$')
        self.assertNotIn('acct-1', repr(result))
        self.assertRegex(result['observed_at_utc'], r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')
        self.assertEqual(result['stock'], {
            'C10': {'code': 'C10', 'status': 'observed', 'privateStockCount': 0,
                    'overseasStockCount': 5, 'postStockCount': None},
            'C20': {'code': 'C20', 'status': 'missing', 'privateStockCount': None,
                    'overseasStockCount': None, 'postStockCount': None},
        })
        self.assertEqual(session.cdp.send.call_count, 3)

    def test_batch_allows_up_to_twenty_codes(self):
        codes = [f'C{i}' for i in range(1, 21)]
        session = self._make_session(['acct-1'] * 21)
        with patch.object(rfq_stock, 'Session', return_value=session) as session_cls, \
                patch('jlc_agent.account.inventory', return_value=[]):
            result = read_stock_batch(codes)
        session_cls.assert_called_once()
        self.assertEqual(list(result['stock']), codes)

    def test_account_change_mid_batch_raises(self):
        session = self._make_session(['acct-1', 'acct-1', 'acct-2'])
        with patch.object(rfq_stock, 'Session', return_value=session), \
                patch('jlc_agent.account.inventory', return_value=[]):
            with self.assertRaisesRegex(JlcError, 'account changed'):
                read_stock_batch(['C10', 'C20'])

    def test_validation_rejects_before_session(self):
        bad_inputs = [
            [],
            'C10',
            [f'C{i}' for i in range(1, 22)],
            ['C10', 'C10'],
            ['c10'],
            ['C10 '],
            [''],
            [123],
            ['C' + '1' * 52],
        ]
        with patch.object(rfq_stock, 'Session') as session_cls:
            for bad in bad_inputs:
                with self.subTest(bad=bad), self.assertRaises(JlcError):
                    read_stock_batch(bad)  # type: ignore[arg-type]
        session_cls.assert_not_called()
