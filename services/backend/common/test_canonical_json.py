"""规范摘要的等价性测试。

这里不是测「能不能算出一个哈希」，而是钉住一件更要紧的事：本模块对每一种
历史写法都必须逐字节复现原来的摘要。已落库的证据行只会拿旧摘要来核对，
一旦字节变了，历史记录就再也对不上，等于把账本改废了。

所以每个用例都直接跟「原来那行手写 json.dumps」比对，而不是跟一个常量比对。
"""
import hashlib
import json
from decimal import Decimal

from django.test import SimpleTestCase

from common.canonical_json import canonical_json, digest

# 覆盖真实 payload 的几种形态：纯 ASCII、含中文、嵌套字典、列表、含 Decimal。
PAYLOADS = [
    {'order': 12, 'amount': 1000, 'action': 'refund'},
    ['a', 1, {'x': 2, 'y': 3}],
    {'note': '已退款', 'items': [{'name': '上分', 'qty': 2}]},
    {'nested': {'b': 2, 'a': 1}, 'list': [3, 1, 2]},
    [],
    {},
]


class DigestMatchesHistoricalFormsTest(SimpleTestCase):
    """每一种历史写法都要逐字节等值。"""

    def test_canonical_form_matches_sorted_ascii_compact(self):
        for payload in PAYLOADS:
            expected = hashlib.sha256(
                json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
            ).hexdigest()
            with self.subTest(payload=payload):
                self.assertEqual(digest(payload), expected)

    def test_explicit_ensure_ascii_true_matches_default(self):
        for payload in PAYLOADS:
            expected = hashlib.sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=True,
                           separators=(',', ':')).encode()
            ).hexdigest()
            with self.subTest(payload=payload):
                self.assertEqual(digest(payload), expected)

    def test_ascii_safe_false_matches_ensure_ascii_false(self):
        for payload in PAYLOADS:
            expected = hashlib.sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=False,
                           separators=(',', ':')).encode('utf-8')
            ).hexdigest()
            with self.subTest(payload=payload):
                self.assertEqual(digest(payload, ascii_safe=False), expected)

    def test_sorted_keys_false_matches_insertion_order(self):
        for payload in PAYLOADS:
            expected = hashlib.sha256(
                json.dumps(payload, sort_keys=False, separators=(',', ':')).encode()
            ).hexdigest()
            with self.subTest(payload=payload):
                self.assertEqual(digest(payload, sorted_keys=False), expected)

    def test_allow_nan_false_matches_strict_form(self):
        for payload in PAYLOADS:
            expected = hashlib.sha256(
                json.dumps(payload, sort_keys=True, separators=(',', ':'),
                           allow_nan=False).encode()
            ).hexdigest()
            with self.subTest(payload=payload):
                self.assertEqual(digest(payload, allow_nan=False), expected)

    def test_stringify_unknown_matches_default_str(self):
        payload = {'amount': Decimal('12.30'), 'day': '2026-12-07'}
        expected = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(',', ':'), default=str).encode()
        ).hexdigest()
        self.assertEqual(digest(payload, stringify_unknown=True), expected)

    def test_loose_separators_match_default_dumps(self):
        payload = ['a', {'x': 1, 'y': 2}]
        expected = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        self.assertEqual(digest(payload, compact=False), expected)

    def test_unsorted_utf8_combination_matches_direct_dumps(self):
        """三处「意图指纹」用 sorted_keys=False + ascii_safe=False，必须逐字节一致。"""
        for payload in PAYLOADS:
            expected = hashlib.sha256(
                json.dumps(payload, ensure_ascii=False,
                           separators=(',', ':')).encode()
            ).hexdigest()
            with self.subTest(payload=payload):
                self.assertEqual(
                    digest(payload, sorted_keys=False, ascii_safe=False), expected)


class DigestSemanticsTest(SimpleTestCase):
    """把「哪种写法会改变摘要」钉住，避免有人以为这些开关可以随便翻。"""

    def test_chinese_payload_differs_between_ascii_modes(self):
        payload = {'note': '已退款'}
        self.assertNotEqual(digest(payload), digest(payload, ascii_safe=False))

    def test_order_matters_when_keys_are_not_sorted(self):
        payload = {'b': 1, 'a': 2}
        self.assertNotEqual(digest(payload), digest(payload, sorted_keys=False))

    def test_sort_keys_only_matters_inside_dicts(self):
        # 列表本身的顺序由 payload 决定；只有列表里的多键字典会受 sort_keys 影响。
        single_key = [{'a': 2}]
        self.assertEqual(digest(single_key), digest(single_key, sorted_keys=False))

        two_keys = [{'b': 1, 'a': 2}]
        self.assertNotEqual(digest(two_keys), digest(two_keys, sorted_keys=False))

    def test_nan_is_rejected_in_strict_mode(self):
        payload = {'value': float('nan')}
        with self.assertRaises(ValueError):
            digest(payload, allow_nan=False)
        # 默认模式沿用 json 行为，把 NaN 写成字面量 NaN，历史调用依赖这一点。
        self.assertEqual(digest(payload), hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
        ).hexdigest())

    def test_canonical_json_is_the_input_of_digest(self):
        payload = {'z': 1, 'a': [2, 3]}
        raw = canonical_json(payload)
        self.assertEqual(raw, '{"a":[2,3],"z":1}')
        self.assertEqual(digest(payload), hashlib.sha256(raw.encode('utf-8')).hexdigest())