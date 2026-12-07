"""`common.params` / `common.booleans` 的口径测试。

前端把开关写成什么、后端认什么，是接口契约的一部分；这里用测试把「认哪些写法」
钉死，改口径必须先改这份测试。
"""
from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from common.booleans import parse_token
from common.params import parse_flag, truthy


class ParseTokenTest(SimpleTestCase):
    def test_truthy_tokens(self):
        for value in ('1', 'true', 'TRUE', 'True', ' yes ', 'on', 1, True):
            self.assertTrue(parse_token(value), value)

    def test_falsy_tokens(self):
        for value in ('0', 'false', 'FALSE', 'no', 'off', 0, False):
            self.assertFalse(parse_token(value), value)

    def test_unknown_tokens_are_none(self):
        for value in ('', 'maybe', '2', None):
            self.assertIsNone(parse_token(value), value)


class TruthyTest(SimpleTestCase):
    def test_coerces_known_tokens(self):
        self.assertTrue(truthy('true'))
        self.assertTrue(truthy(1))
        self.assertFalse(truthy('0'))
        self.assertFalse(truthy(False))

    def test_unknown_falls_back_to_default(self):
        self.assertFalse(truthy('maybe'))
        self.assertTrue(truthy('maybe', default=True))
        self.assertFalse(truthy(None))
        self.assertTrue(truthy(None, default=True))


class ParseFlagTest(SimpleTestCase):
    def test_accepts_known_tokens(self):
        self.assertIs(parse_flag('1'), True)
        self.assertIs(parse_flag('false'), False)
        self.assertIs(parse_flag(True), True)

    def test_unknown_token_is_none_so_callers_keep_their_own_error_shape(self):
        self.assertIsNone(parse_flag('maybe'))
        self.assertIsNone(parse_flag(None))
