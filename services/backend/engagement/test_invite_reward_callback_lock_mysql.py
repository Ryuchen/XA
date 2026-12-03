"""Verify the authenticated callback and invite award share the original-order lock."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from io import BytesIO
from secrets import token_hex
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.core.handlers.asgi import ASGIRequest
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from common.mysql_test_support import require_disposable_mysql
from console.test_invite_referral_binding import FIRST_HOST, SECOND_HOST, _staff
from integrations.wechatpay_test_callback import isolated_callback
from orders.direct_callback_models import DirectCallbackEnvelopeBody
from orders.direct_payment import test_domain_available
from orders.direct_payment_delivery_models import DirectPaymentInbox
from orders.models import Order
from orders.tests.test_release_flow import settlement_time
from stores.context import store_context
from stores.db import connection, transaction
from stores.middleware import StoreMiddleware
from stores.models import Store

from .confirmation import aftersale_deadline, process_order
from .invite_reward import POINT_KIND, award_invite_reward
from .models import InviteRewardReceipt, PointLedger
from .test_invite_reward_direct import DIRECT_INVITE_TEST_SETTINGS, InviteRewardDirectPaymentFixture


MYSQL_SETTINGS = os.environ.get('DJANGO_SETTINGS_MODULE')
CERTIFICATE_MYSQL = MYSQL_SETTINGS == 'config.certificate_mysql_test_settings'


@skipUnless(MYSQL_SETTINGS in {'config.mysql_test_settings', 'config.certificate_mysql_test_settings'},
            'Requires a registered disposable MySQL test database')
@override_settings(**DIRECT_INVITE_TEST_SETTINGS)
class InviteRewardCallbackRaceMySQLTest(InviteRewardDirectPaymentFixture, TransactionTestCase):
    databases = {'default', 'store_b'} if CERTIFICATE_MYSQL else {'default'}
    store_alias = 'store_b' if CERTIFICATE_MYSQL else 'default'
    store_slug = 'xinan' if CERTIFICATE_MYSQL else 'shenglang'
    store_host = SECOND_HOST if CERTIFICATE_MYSQL else FIRST_HOST
    request_id = 'award-callback-race'
    notification_id = 'invite-race-success'

    def setUp(self):
        require_disposable_mysql(connections[self.store_alias])
        # Check the real simulator boundary before seeding any business fixture.
        with store_context(Store(slug=self.store_slug, database_alias=self.store_alias)):
            if not test_domain_available():
                self.skipTest(f'Direct-payment test-domain gate rejects {MYSQL_SETTINGS} on {self.store_alias}')
        self.configure_test_callback()

    def connection_id(self):
        self.assertEqual(transaction.get_connection().alias, self.store_alias)
        with connection.cursor() as cursor:
            cursor.execute('SELECT CONNECTION_ID(), DATABASE(), @@session.transaction_isolation')
            session_id, schema, isolation = cursor.fetchone()
        self.assertEqual(schema, connections[self.store_alias].settings_dict['NAME'])
        self.assertEqual(isolation, 'READ-COMMITTED')
        return session_id

    def wait_for_order_lock(self, holder, requester, order_id, released):
        # Use the callback connection for observation. The award connection is
        # inside its real SELECT FOR UPDATE during this query.
        deadline = monotonic() + 10
        with connection.cursor() as cursor:
            while not released.is_set() and monotonic() < deadline:
                cursor.execute("""
                    SELECT requested.LOCK_DATA
                      FROM performance_schema.data_lock_waits AS waits
                      JOIN performance_schema.data_locks AS requested
                        ON requested.ENGINE = waits.ENGINE
                       AND requested.ENGINE_LOCK_ID = waits.REQUESTING_ENGINE_LOCK_ID
                      JOIN performance_schema.threads AS requester
                        ON requester.THREAD_ID = waits.REQUESTING_THREAD_ID
                      JOIN performance_schema.threads AS holder
                        ON holder.THREAD_ID = waits.BLOCKING_THREAD_ID
                     WHERE requester.PROCESSLIST_ID = %s AND holder.PROCESSLIST_ID = %s
                       AND requested.OBJECT_SCHEMA = DATABASE() AND requested.OBJECT_NAME = %s
                       AND requested.INDEX_NAME = 'PRIMARY' AND requested.LOCK_TYPE = 'RECORD'
                       AND requested.LOCK_DATA = %s
                """, [requester, holder, Order._meta.db_table, str(order_id)])
                if cursor.fetchone():
                    return
                released.wait(0.05)
        self.fail(f'Award session {requester} never waited on order {order_id} held by callback session {holder}')

    def run_race(self, *, matches_original):
        sample = self.invite(slug=self.store_slug, alias=self.store_alias, host=self.store_host)
        with store_context(sample.store):
            self.check_concurrent_award(sample, matches_original=matches_original)

    def check_concurrent_award(self, sample, *, matches_original):
        rule_id = self.configure(sample)
        intent = self.prepare_direct(sample, 'invite-race-direct')
        channel_paid_at = timezone.now()
        wallet = self.pay(sample, 'invite-race-later-wallet')
        self.assertLess(channel_paid_at, wallet.payment.created_at)
        self.assertEqual(intent.order.payment_status, Order.PaymentStatus.UNPAID)
        staff, _, _ = _staff('report:view', 'report:audit')
        ordinary = self.complete_and_approve(wallet.id, wallet.player, staff)
        due = max(aftersale_deadline(ordinary), ordinary.consumption_ready_at) + timedelta(seconds=1)
        with store_context(sample.store), settlement_time(due):
            process_order(ordinary.pk)
        ordinary.refresh_from_db()
        self.assertIsNotNone(ordinary.settled_at)

        payload = {
            'appid': intent.appid, 'mchid': intent.mchid, 'out_trade_no': intent.merchant_order_no,
            'transaction_id': 'tx-invite-race', 'trade_type': 'JSAPI', 'trade_state': 'SUCCESS',
            'success_time': channel_paid_at.isoformat(),
            'payer': {'openid': intent.openid if matches_original else 'unrelated-payer'},
            'amount': {'total': intent.amount_fen, 'payer_total': intent.amount_fen,
                       'currency': 'CNY', 'payer_currency': 'CNY'},
        }
        body = self.envelope(payload, event_id=self.notification_id, encryption_nonce=token_hex(6))
        body_hash = sha256(body).hexdigest()
        request = ASGIRequest({
            'type': 'http', 'method': 'POST', 'path': '/isolated/wechatpay/callback', 'query_string': b'',
            'scheme': 'http', 'server': (sample.host, 80),
            'headers': [(b'host', sample.host.encode('ascii')), (b'content-type', b'application/json'),
                        (b'content-length', str(len(body)).encode('ascii')),
                        *((name.encode('ascii'), value.encode('ascii')) for name, value in self.headers(body).items())],
        }, BytesIO(body))
        staged, released = Event(), Event()
        callback_state = {}
        original_save = DirectCallbackEnvelopeBody.save
        award_session = self.connection_id()

        def save_at_checkpoint(observation, *args, **kwargs):
            original_save(observation, *args, **kwargs)
            if not observation.accepted or observation.body_hash != body_hash:
                return
            try:
                self.assertTrue(connection.in_atomic_block)
                row = DirectPaymentInbox.objects.get(merchant_id=intent.mchid, notification_id=self.notification_id)
                self.assertEqual((row.status, row.intent_id), ('PENDING', None))
                callback_session = self.connection_id()
                callback_state.update(connection_id=callback_session, inbox_id=row.pk)
                staged.set()
                if matches_original:
                    self.wait_for_order_lock(callback_session, award_session, intent.order_id, released)
                    callback_state['observed_order_lock_wait'] = True
                else:
                    self.assertTrue(released.wait(15), 'Award did not return before the callback commit')
            except Exception as exc:
                callback_state['checkpoint_error'] = exc
                staged.set()
                raise

        def receive():
            try:
                response = StoreMiddleware(isolated_callback)(request)
                self.assertEqual(response.headers.get('X-Store-Slug'), sample.store.slug)
                self.assertEqual(request.store.pk, sample.store.pk)
                self.assertEqual(request.store.database_alias, self.store_alias)
                return response.status_code
            finally:
                connections.close_all()

        # The signing fixture uses a fixed synthetic header time. Limit the
        # clock patch to signature verification, independently of award time.
        with (ThreadPoolExecutor(max_workers=1) as pool,
              patch.object(DirectCallbackEnvelopeBody, 'save', new=save_at_checkpoint),
              patch('integrations.wechatpay_v3.time', SimpleNamespace(time=lambda: 1700000000))):
            callback = pool.submit(receive)
            try:
                self.assertTrue(staged.wait(10), 'Callback did not reach the durable inbox checkpoint')
                if error := callback_state.get('checkpoint_error'):
                    raise error
                self.assertNotEqual(callback_state['connection_id'], award_session)
                with store_context(sample.store):
                    visible_before_award = DirectPaymentInbox.objects.filter(pk=callback_state['inbox_id']).exists()
                    self.assertFalse(visible_before_award)
                    self.assertFalse(DirectCallbackEnvelopeBody.objects.filter(body_hash=body_hash).exists())
                    with patch('django.utils.timezone.now', return_value=due):
                        decision = award_invite_reward(sample.reference_id, self.request_id)
                award_finished_before_release = not callback.done()
            finally:
                released.set()
            callback_status = callback.result(timeout=15)

        if error := callback_state.get('checkpoint_error'):
            raise error
        self.assertEqual(callback_status, 204)
        with store_context(sample.store):
            row = DirectPaymentInbox.objects.get(pk=callback_state['inbox_id'])
            self.assertEqual((row.status, row.intent_id), ('PENDING', None))
            self.assertTrue(DirectCallbackEnvelopeBody.objects.filter(body_hash=body_hash, accepted=True).exists())
            with patch('django.utils.timezone.now', return_value=due):
                replayed = award_invite_reward(sample.reference_id, self.request_id)
            award_count = InviteRewardReceipt.objects.count()
            points_count = PointLedger.objects.filter(kind=POINT_KIND).count()
        print('invite_callback_race ' + json.dumps({
            'store_alias': self.store_alias, 'store_slug': sample.store.slug,
            'callback_connection': callback_state['connection_id'], 'award_connection': award_session,
            'original_order': intent.order_id, 'wallet_order': wallet.id, 'inbox': row.pk,
            'inbox_visible_before_award': visible_before_award, 'callback_http_status': callback_status,
            'matches_original': matches_original,
            'observed_order_lock_wait': callback_state.get('observed_order_lock_wait', False),
            'award_returned_while_callback_held': award_finished_before_release if not matches_original else None,
            'award_state': decision.state, 'award_order': decision.order_id, 'replay_state': replayed.state,
            'award_receipts': award_count, 'award_point_entries': points_count,
        }, sort_keys=True), flush=True)

        if matches_original:
            self.assertTrue(callback_state['observed_order_lock_wait'])
            self.assertEqual((decision.state, decision.order_id), ('REVIEW', intent.order_id))
            self.assertEqual((replayed.state, replayed.order_id), ('REVIEW', intent.order_id))
            self.assertEqual((award_count, points_count), (0, 0))
        else:
            self.assertTrue(award_finished_before_release)
            self.assertEqual((decision.state, decision.order_id), ('AWARDED', wallet.id))
            self.assertEqual((replayed.state, replayed.receipt.pk), ('REPLAYED', decision.receipt.pk))
            self.assertEqual((decision.receipt.rule_id, decision.receipt.ledger.amount), (rule_id, 250))
            self.assertEqual((award_count, points_count), (1, 1))

    def test_wrong_payer_callback_does_not_block_wallet_award(self):
        self.run_race(matches_original=False)

    def test_award_waits_for_matching_callback_to_commit(self):
        self.run_race(matches_original=True)
