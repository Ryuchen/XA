from django.test import SimpleTestCase

from common.api_envelope import error_payload, error_response, fail, json_response


class ErrorPayloadTests(SimpleTestCase):
    def test_payload_has_three_canonical_keys(self):
        self.assertEqual(
            error_payload(409, 'REFUND_REQUEST_CONFLICT', '该订单正在退款，请稍后再试'),
            {'code': 409, 'errorCode': 'REFUND_REQUEST_CONFLICT', 'msg': '该订单正在退款，请稍后再试'},
        )

    def test_extra_fields_are_kept(self):
        payload = error_payload(400, 'INVALID', '字段有误', data={'fields': ['amount']})
        self.assertEqual(payload['data'], {'fields': ['amount']})
        self.assertEqual(payload['code'], 400)

    def test_json_response_sets_no_store(self):
        response = json_response({'ok': True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response['Pragma'], 'no-cache')

    def test_error_response_carries_status_and_no_store(self):
        response = error_response(503, 'UNAVAILABLE', '暂不可用')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data['errorCode'], 'UNAVAILABLE')
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_fail_uses_explicit_business_code(self):
        response = fail('缺少参数', 400, code='PLATFORM_LOGIN_INVALID')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data,
            {'code': 400, 'errorCode': 'PLATFORM_LOGIN_INVALID', 'msg': '缺少参数'},
        )

    def test_fail_requires_business_code(self):
        with self.assertRaises(TypeError):
            fail('缺少参数')  # noqa: PLW0108 - 故意漏传 code
