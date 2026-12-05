import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stock_bridge as stock
import stock_api as api

URL = 'https://www.musinsa.com/products/7280393'


def available():
    return {'source': 'musinsa_api', 'http_status': 200, 'result': 'SUCCESS',
            'goods_no': 7280393, 'goods_sale_type': 'SALE',
            'is_out_of_stock': False, 'price_is_sale': True, 'is_sale': False,
            'price': 14070, 'style_no': 'MMETP6Z60-DE'}


class ApiTests(unittest.TestCase):
    def test_used_available_even_when_top_level_is_sale_false(self):
        self.assertEqual(api.classify(URL, available()), 'available')

    def test_regular_price_flag_is_not_a_stock_gate(self):
        self.assertEqual(api.classify(URL, {**available(), 'price_is_sale': False,
                                          'price': 19900}), 'available')
        self.assertEqual(api.classify(URL, {**available(), 'price_is_sale': True,
                                          'goods_sale_type': 'SOLDOUT',
                                          'is_out_of_stock': True}), 'sold_out')

    def test_only_explicit_matching_soldout_is_actionable(self):
        row = {**available(), 'goods_sale_type': 'SOLDOUT', 'is_out_of_stock': True,
               'price_is_sale': False}
        self.assertEqual(api.classify(URL, row), 'sold_out')
        for changes in ({'goods_no': 1}, {'result': 'FAIL'}, {'http_status': 404},
                        {'goods_sale_type': 'SALE'}, {'is_out_of_stock': False},
                        {'is_out_of_stock': 'true'}, {'blocked': True}):
            with self.subTest(changes=changes):
                self.assertEqual(api.classify(URL, {**row, **changes}), 'unverified')

    def test_errors_missing_fields_and_conflicts_do_not_become_available(self):
        for changes in ({'http_status': 403}, {'http_status': 429}, {'http_status': 500},
                        {'goods_no': None}, {'goods_sale_type': None},
                        {'is_out_of_stock': None}, {'goods_sale_type': 'STAND_BY_SALE'},
                        {'goods_sale_type': 'SOLDOUT'}, {'is_out_of_stock': True},
                        {'price': 0}, {'source': 'other'}, {'error_type': 'TimeoutError'}):
            with self.subTest(changes=changes):
                self.assertEqual(api.classify(URL, {**available(), **changes}), 'unverified')

    def test_default_scan_transport_is_api_without_browser_fallback(self):
        self.assertTrue(issubclass(stock.Bridge, api.ApiClient))
        self.assertEqual(stock.classify(URL, available()), 'available')

    def test_transport_only_executes_existing_readonly_autotune_api(self):
        calls = []
        def run(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, api.PREFIX + json.dumps(available()), '')
        client = api.ApiClient(runner=run)
        self.assertEqual(client.snapshot(URL), available())
        command, kwargs = calls[0]
        self.assertEqual(command[:3], ['docker', 'exec', '-i'])
        self.assertFalse(kwargs.get('shell', False))
        self.assertLessEqual(kwargs['timeout'], 35)
        if os.name == 'nt':
            self.assertEqual(kwargs['creationflags'] & 0x08000000, 0x08000000)
        self.assertIn('7280393', kwargs['input'])
        self.assertIn('_musinsa_session', kwargs['input'])
        self.assertNotIn('tabs.open', kwargs['input'])
        self.assertNotIn('Cookie', kwargs['input'])

    def test_invalid_source_never_starts_process(self):
        def fail(*a, **k):
            self.fail('unexpected process')
        client = api.ApiClient(runner=fail)
        for url in ('https://evil.test/products/7280393', URL + '?redirect=evil',
                    'https://www.musinsa.com/products/1;echo'):
            with self.assertRaises(ValueError):
                client.snapshot(url)

    def test_invalid_process_payload_fails_closed(self):
        for body, code in (('private stderr secret', 1), ('not-json', 0),
                           (api.PREFIX + '{}', 0),
                           (api.PREFIX + json.dumps({**available(), 'goods_no': 1}), 0)):
            client = api.ApiClient(runner=lambda *a, **k: subprocess.CompletedProcess([], code, body, 'secret'))
            with self.assertRaises(ValueError) as error:
                client.snapshot(URL)
            self.assertNotIn('secret', str(error.exception))

    def test_api_sold_protection_and_consumer_status_are_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            row = {'pid': '7280393', 'source_url': URL, 'mappings': [
                {'owner': '임귀태', 'serial': 's', 'daangn_url': 'https://www.daangn.com/a',
                 'protected_transaction': True}]}
            class FakeApi:
                request_interval = 0.2
                source_name = 'musinsa_api'
                def snapshot(self, url):
                    return {**available(), 'goods_sale_type': 'SOLDOUT',
                            'is_out_of_stock': True, 'price_is_sale': False}
                def close(self):
                    pass
            with patch.object(stock, 'discover', return_value=([row], [])), \
                 patch.object(stock, 'Bridge', FakeApi), patch.object(stock.time, 'sleep'):
                result = stock.scan(root, root, 1)
            self.assertEqual(result['rows'][0]['state'], 'sold_out')
            self.assertEqual(result['source_mode'], 'musinsa_api')
            self.assertEqual(json.loads((root / 'stock-known.json').read_text())['7280393']['source_mode'], 'musinsa_api')
            self.assertEqual(result['rows'][0]['queue_action'], 'protected_excluded')
            self.assertEqual(result['rows'][0]['evidence']['source'], 'musinsa_api')
            self.assertEqual(json.loads((root / 'hide-queue.json').read_text()), {})

    def test_http200_api_failure_stops_batch_and_enters_backoff(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            rows = [{'pid': pid, 'source_url': 'https://www.musinsa.com/products/' + pid,
                     'mappings': []} for pid in ('7280393', '7574415')]
            class FakeApi:
                source_name = 'musinsa_api'
                calls = 0
                def snapshot(self, url):
                    self.calls += 1
                    return {**available(), 'result': 'FAIL'}
                def close(self):
                    pass
            client = FakeApi()
            with patch.object(stock, 'discover', return_value=(rows, [])), \
                 patch.object(stock, 'Bridge', return_value=client), patch.object(stock.time, 'sleep'):
                result = stock.scan(root, root, 2)
            self.assertEqual(client.calls, 1)
            self.assertTrue(result['blocked'])
            self.assertEqual(result['rows'][0]['state'], 'unverified')
            self.assertEqual(stock.source_delay(result, 1), 180)
            self.assertFalse(result['all_verified'])


if __name__ == '__main__':
    unittest.main()
