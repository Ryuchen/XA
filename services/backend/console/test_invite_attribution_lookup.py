import json
from contextlib import ExitStack
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount, StoreRoutingSnapshot
from console.test_invite_referral_binding import (
    ADMIN_HOST, FIRST_ALIAS, FIRST_HOST, SECOND_HOST, SHARE_URL, _boss, _client, _legacy, _payload, _profile, _staff, _store,
)
from engagement.models import PointLedger, RewardClaim
from engagement.retirement import preview_retirement, retire
from stores.context import store_context
from stores.hosts import INVITE_ATTRIBUTION_LOOKUP_PATH
from wallet.models import IdempotencyKey, Transaction

from .invite_referral_binding import AUDIT_RESOURCE, SCOPE
from .models import AdminAuditLog


LOOKUP = INVITE_ATTRIBUTION_LOOKUP_PATH


class LookupFixture:
    def bind(self, store, host):
        with store_context(store):
            inviter = _boss(f'{store.slug}-inviter', pk=817005, account_no='QA817005')
            owner = _boss(f'{store.slug}-owner', pk=817006, account_no='QA817006')
            _legacy(inviter)
            _legacy(owner)
            operator, actor, role = _staff('user:view', 'user:edit', 'user:retire')
            sharer = _client(inviter, host)
        shared = sharer.get(SHARE_URL)
        self.assertEqual(shared.status_code, 200, shared.content)
        code = shared.data['data']['invite_code']
        binding = operator.patch(_profile(owner), _payload(code), format='json')
        self.assertEqual(binding.status_code, 200, binding.content)
        receipt = binding.data['data']
        return operator, actor, role, owner, inviter, code, receipt

    def lookup(self, client, owner, code, receipt, **kwargs):
        return client.post(LOOKUP, {'owner_id': owner.pk, 'invite_code': code,
                                    'reference_id': receipt['reference_id']}, format='json', **kwargs)

    def assert_lookup(self, response, state, record=None, reason=''):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response.data['code'], 0)
        result = response.data['data']
        self.assertEqual(set(result), {'state', 'reason', 'record'})
        self.assertEqual(result['state'], state)
        self.assertIn(reason, result['reason'])
        self.assertEqual(result['record'], record)

    @staticmethod
    def shown_receipt(receipt):
        return {'reference_id': str(receipt['reference_id']), 'inviter_account_id': str(receipt['inviter_account_id']),
                'source_version': receipt['source_version'], 'client_request_id': receipt['client_request_id']}


@override_settings(ALLOWED_HOSTS=[ADMIN_HOST, FIRST_HOST], LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False)
class InviteAttributionLookupTests(LookupFixture, TestCase):
    databases = {'default', FIRST_ALIAS}

    def setUp(self):
        self.store = _store('shenglang', FIRST_ALIAS)
        self.operator, self.actor, self.role, self.owner, self.inviter, self.code, self.receipt = self.bind(self.store, FIRST_HOST)
        self.original = self.shown_receipt(self.receipt)

    def test_exact_receipt_and_mismatches_while_reading_without_edit_permission(self):
        with store_context(self.store):
            other, _, _ = _staff('user:view')
            manager, _, _ = _staff('role:edit')
        self.assertEqual(manager.patch(f'/api/admin/roles/{self.role.pk}/', {'permissions': ['user:view']},
                                       format='json').status_code, 200)
        result = self.operator.post(LOOKUP, {'owner_id': str(self.owner.pk), 'invite_code': self.code,
                                             'reference_id': self.original['reference_id']}, format='json')
        self.assert_lookup(result, 'CONFIRMED', self.original)
        self.assertEqual(result.data['data']['reason'], '')
        self.assertNotIn(self.code, result.content.decode())
        for client, owner, code, receipt, reason in (
            (other, self.owner, self.code, self.receipt, '原登记凭证待核对'),
            (self.operator, self.inviter, self.code, self.receipt, '原登记凭证待核对'),
            (self.operator, self.owner, self.code, {'reference_id': self.receipt['reference_id'] + 1}, '原登记凭证待核对'),
            (self.operator, self.owner, self.code + 'changed', self.receipt, '邀请码无效或不适用于本店'),
        ):
            self.assert_lookup(self.lookup(client, owner, code, receipt), 'REVIEW', reason=reason)
        self.assertEqual(self.lookup(APIClient(HTTP_HOST=ADMIN_HOST), self.owner, self.code, self.receipt).status_code, 401)

    def test_revocation_and_new_staff_cycle_hide_the_record(self):
        with store_context(self.store):
            manager, _, _ = _staff('role:edit')
        role_url = f'/api/admin/roles/{self.role.pk}/'
        self.assertEqual(manager.patch(role_url, {'permissions': ['user:edit']}, format='json').status_code, 200)
        self.assertEqual(self.lookup(self.operator, self.owner, self.code, self.receipt).status_code, 403)
        self.assertEqual(manager.patch(role_url, {'permissions': ['user:view']}, format='json').status_code, 200)
        with store_context(self.store):
            ClubAccount.objects.filter(pk=self.actor.pk).update(business_cycle=self.actor.business_cycle + 1)
            self.actor.refresh_from_db()
            new_operator = _client(self.actor, ADMIN_HOST)
        self.assertEqual(self.lookup(self.operator, self.owner, self.code, self.receipt).status_code, 403)
        self.assert_lookup(self.lookup(new_operator, self.owner, self.code, self.receipt), 'REVIEW',
                           reason='原登记凭证待核对')

    def test_old_code_preserves_historical_receipt_after_inviter_leaves(self):
        with store_context(self.store):
            preview = preview_retirement(self.inviter, self.actor)
            self.assertTrue(preview['can_retire'], preview)
            retired = retire(self.inviter, self.actor, '合成账号退出门店验证旧码', preview['confirmation_token'])
            sharer = _client(retired, FIRST_HOST)
        self.assert_lookup(self.lookup(self.operator, self.owner, self.code, self.receipt), 'REVIEW', self.original,
                           '原邀请码已失效')
        new_code = sharer.get(SHARE_URL).data['data']['invite_code']
        self.assertNotEqual(new_code, self.code)
        self.assert_lookup(self.lookup(self.operator, self.owner, new_code, self.receipt), 'REVIEW',
                           reason='原登记凭证待核对')
        with store_context(self.store):
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.inviter_id, self.inviter.pk)
            self.assertEqual(IdempotencyKey.objects.filter(scope=SCOPE).count(), 1)

    def test_changed_relationship_and_changed_boss_identity_are_pending(self):
        with store_context(self.store):
            other = _boss('lookup-other-inviter')
            ClubAccount.objects.filter(pk=self.owner.pk).update(inviter=other)
        self.assert_lookup(self.lookup(self.operator, self.owner, self.code, self.receipt), 'REVIEW', self.original,
                           '当前推荐关系与原登记不一致')
        with store_context(self.store):
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.inviter_id, other.pk)
            ClubAccount.objects.filter(pk=self.owner.pk).update(account_type=ClubAccount.AccountType.PROVIDER)
        self.assert_lookup(self.lookup(self.operator, self.owner, self.code, self.receipt), 'REVIEW', self.original,
                           '原老板账号状态或周期已变化')

    def test_ambiguous_evidence_is_not_confirmed(self):
        with store_context(self.store):
            unexpected = _boss('lookup-legacy-inviter')
            other_legacy = _legacy(unexpected)
            legacy_owner = other_legacy.__class__.objects.get(username=self.owner.username)
            legacy_owner.inviter = other_legacy
            legacy_owner.save(update_fields=['inviter'])
        self.assert_lookup(self.lookup(self.operator, self.owner, self.code, self.receipt), 'REVIEW', self.original,
                           '当前推荐关系与原登记不一致')
        with store_context(self.store):
            audit = AdminAuditLog.objects.get(resource=AUDIT_RESOURCE)
            audit.pk = None
            audit.request_body = {**audit.request_body, 'reference_id': audit.request_body['reference_id'] + 1}
            audit.save(force_insert=True)
        self.assert_lookup(self.lookup(self.operator, self.owner, self.code, self.receipt), 'REVIEW',
                           reason='原登记凭证待核对')
        with store_context(self.store):
            self.owner.refresh_from_db()
            legacy_owner.refresh_from_db()
            self.assertEqual((self.owner.inviter_id, legacy_owner.inviter_id), (self.inviter.pk, other_legacy.pk))

    def test_requires_exactly_one_of_each_lookup_field(self):
        valid = {'owner_id': self.owner.pk, 'invite_code': self.code, 'reference_id': self.receipt['reference_id']}
        for query in ({**valid, 'store': self.store.slug}, {**valid, 'reference_id': True},
                      {**valid, 'owner_id': 2 ** 63}, {**valid, 'invite_code': [self.code]}):
            self.assertEqual(self.operator.post(LOOKUP, query, format='json').status_code, 400)
        duplicate = json.dumps(valid)[:-1] + ', "reference_id": 1}'
        self.assertEqual(self.operator.post(LOOKUP, duplicate, content_type='application/json').status_code, 400)


@skipUnless('store_b' in settings.DATABASES, 'Requires two isolated stores')
@override_settings(ALLOWED_HOSTS=[ADMIN_HOST, FIRST_HOST, SECOND_HOST], LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False)
class InviteAttributionLookupStoreTests(LookupFixture, TransactionTestCase):
    databases = {'default', FIRST_ALIAS, 'store_b'} if 'store_b' in settings.DATABASES else {'default', FIRST_ALIAS}
    reset_sequences = True

    def test_same_numeric_ids_in_two_stores_and_no_sql_writes(self):
        first, second = _store('shenglang', FIRST_ALIAS), _store('xinan', 'store_b')
        first_operator, first_actor, _, first_owner, first_inviter, first_code, first_receipt = self.bind(first, FIRST_HOST)
        second_operator, second_actor, _, second_owner, second_inviter, second_code, second_receipt = self.bind(second, SECOND_HOST)
        self.assertEqual((first_actor.pk, first_owner.pk, first_inviter.pk, first_receipt),
                         (second_actor.pk, second_owner.pk, second_inviter.pk, second_receipt))
        self.assertNotEqual(first_code, second_code)
        counts = {}
        for store in (first, second):
            with store_context(store):
                StoreRoutingSnapshot.objects.filter(pk=1).delete()
                counts[store.slug] = (AdminAuditLog.objects.count(), IdempotencyKey.objects.count(),
                                      Transaction.objects.count(), PointLedger.objects.count(), RewardClaim.objects.count())
        mutations = []

        def capture(execute, sql, params, many, context):
            if sql.lstrip().split()[0].upper() in {'INSERT', 'UPDATE', 'DELETE', 'REPLACE'}:
                mutations.append((context['connection'].alias, sql))
            return execute(sql, params, many, context)

        with ExitStack() as stack:
            for alias in self.databases:
                stack.enter_context(connections[alias].execute_wrapper(capture))
            for operator, owner, code, receipt, host in (
                (first_operator, first_owner, first_code, first_receipt, FIRST_HOST),
                (second_operator, second_owner, second_code, second_receipt, SECOND_HOST),
            ):
                for entry in (ADMIN_HOST, host):
                    confirmed = self.lookup(operator, owner, code, receipt, HTTP_HOST=entry)
                    self.assert_lookup(confirmed, 'CONFIRMED', self.shown_receipt(receipt))
            self.assert_lookup(self.lookup(second_operator, second_owner, first_code, first_receipt), 'REVIEW',
                               reason='邀请码无效或不适用于本店')
            self.assert_lookup(self.lookup(first_operator, first_owner, second_code, second_receipt), 'REVIEW',
                               reason='邀请码无效或不适用于本店')
            self.assertEqual(self.lookup(first_operator, first_owner, first_code, first_receipt,
                                         HTTP_HOST=SECOND_HOST).status_code, 401)
            self.assertEqual(self.lookup(first_operator, first_owner, first_code, first_receipt,
                                         HTTP_X_STORE_SLUG=second.slug).status_code, 400)
        self.assertEqual(mutations, [])
        for store, owner, inviter in ((first, first_owner, first_inviter), (second, second_owner, second_inviter)):
            with store_context(store):
                owner.refresh_from_db()
                self.assertEqual(owner.inviter_id, inviter.pk)
                self.assertFalse(StoreRoutingSnapshot.objects.exists())
                self.assertEqual((AdminAuditLog.objects.count(), IdempotencyKey.objects.count(), Transaction.objects.count(),
                                  PointLedger.objects.count(), RewardClaim.objects.count()), counts[store.slug])
