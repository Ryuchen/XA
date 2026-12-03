from functools import partial
from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from coupons.models import Coupon, UserCoupon
from engagement.models import LotteryBatch, LotteryCampaign, LotteryDraw, LotteryPrize, MemberProfile, PointLedger, RewardClaim, RewardItem
from engagement.retirement import preview_retirement, retire
from engagement.services import change_points
from engagement.views import IsPointsMember
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from wallet.models import Transaction
from users.boss_password_recovery import deliver_sms, request_sms, reset_password


@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False)
class LotteryPhysicalClaimTest(TestCase):
    databases = {'default', 'store_b'}
    lottery = '/api/club/lottery/'
    body = {'campaign_id': 35001, 'version': 1, 'client_request_id': 'physical-prize-35'}
    details = {'recipient': '隔离测试收件人', 'address': '隔离测试地址'}

    def setUp(self):
        # SQLite exercises receipt verification and business writes. The shared gate lock requires MySQL.
        self.enterContext(patch('wallet.book_write_gate.lock_wallet_book_gate', return_value=(False, None)))

    @staticmethod
    def client_for(account, host):
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])

    def award(self, store, host, name, **owner_fields):
        with store_context(store):
            owner = ClubAccount.objects.create_account(
                pk=35001, username='lottery-owner', account_type='BOSS', **owner_fields)
            member = MemberProfile.objects.create(account=owner)
            change_points(member, 5000, 'physical-claim-opening-points', 'MANUAL', '隔离测试积分')
            campaign = LotteryCampaign.objects.create(pk=self.body['campaign_id'], name='测试活动', point_cost=10, enabled=True)
            reward = RewardItem.objects.create(code='physical-prize', name=name, kind='PHYSICAL', stock=2,
                                               is_active=True, in_shop=False)
            LotteryPrize.objects.create(campaign=campaign, reward=reward, probability=10000)
            points = RewardItem.objects.create(code='point-prize', name='积分备选奖', kind='POINTS', point_value=1,
                                               is_active=True, in_shop=False)
            LotteryPrize.objects.create(campaign=campaign, reward=points, probability=0)
            boss = self.client_for(owner, host)
            # Keep the real inserts on each store while fixing the fixture IDs.
            # MySQL allocates different sequences when earlier TestCases roll back.
            with (
                patch.object(RewardClaim.objects, 'create', partial(RewardClaim.objects.create, pk=35002)),
                patch.object(LotteryDraw.objects, 'create', partial(LotteryDraw.objects.create, pk=35003)),
            ):
                won = boss.post(self.lottery, self.body, format='json')
            self.assertEqual(won.status_code, 200, won.data)
            return owner, boss, won.data['data']

    def assert_original_book(self, store, owner, claim_id, *, source='LOTTERY'):
        with store_context(store):
            claim = RewardClaim.objects.get(pk=claim_id)
            draw = LotteryDraw.objects.get(claim=claim)
            batch = LotteryBatch.objects.get()
            self.assertEqual((claim.account_id, claim.source, claim.event_key, claim.points_spent,
                              claim.balance_transaction_id, draw.business_cycle, draw.batch_id, draw.point_cost),
                             (owner.pk, source, draw.event_key, 0, None, 1, batch.pk, 10))
            self.assertEqual(list(PointLedger.objects.order_by('pk').values_list(
                'account_id', 'kind', 'amount', 'balance_after')), [
                    (owner.pk, 'MANUAL', 5000, 5000), (owner.pk, 'LOTTERY_COST', -1000, 4000)])
            self.assertEqual(PointLedger.objects.get(kind='LOTTERY_COST').event_key, draw.event_key)
            self.assertEqual(MemberProfile.objects.get(account=owner).points_balance, 4000)
            self.assertEqual((claim.reward.stock, claim.reward.redeemed_count), (1, 1))
            self.assertFalse(Transaction.objects.exists())

    @staticmethod
    def officer(*permissions):
        employee = make_console_user(list(permissions))
        actor = get_or_create_account_for_legacy_user(employee)
        employee.admin_membership.account = actor
        employee.admin_membership.save(update_fields=['account'])
        return actor

    def test_disabled_prize_keeps_owner_history_details_and_original_draw(self):
        left, right = resolve_store(), xinan_store()
        owner, boss, won = self.award(left, 'sl.esports.club', '原实体奖')
        claim_id = won['claim']['id']
        path = f'/api/club/claims/{claim_id}/'

        with store_context(left):
            actor = self.officer('engagement:edit', 'engagement:fulfill')
            staff = self.client_for(actor, 'admin.esports.club')
            prize = RewardItem.objects.get(code='physical-prize')
            points = RewardItem.objects.get(code='point-prize')
            old_coupon = Coupon.objects.create(name='已发历史券', amount=100, is_public=False,
                                               total_qty=1, claimed_qty=1)
            owned_coupon = UserCoupon.objects.create(account=owner, coupon=old_coupon)
            stranger = ClubAccount.objects.create_account(username='lottery-stranger', account_type='BOSS')
            stranger_client = self.client_for(stranger, 'sl.esports.club')
        paused = staff.post(f"/api/admin/lotteries/{self.body['campaign_id']}/configure/", {
            'version': self.body['version'], 'enabled': False,
            'prizes': [{'reward': prize.pk, 'probability': 10000}, {'reward': points.pk, 'probability': 0}],
        }, format='json')
        self.assertEqual(paused.status_code, 200, paused.data)
        disabled = staff.patch(f'/api/admin/club-rewards/{prize.pk}/', {
            'name': '停用后改名的积分奖', 'kind': 'POINTS', 'point_value': 1, 'is_active': False,
        }, format='json')
        self.assertEqual(disabled.status_code, 200, disabled.data)
        current_prize = disabled.data['data']
        self.assertEqual((current_prize['name'], current_prize['kind'], current_prize['is_active']),
                         ('停用后改名的积分奖', 'POINTS', False))

        self.assertEqual(boss.get('/api/club/claims/').data['data'], [won['claim']])
        self.assertEqual((won['claim']['name_snapshot'], won['claim']['kind_snapshot'], won['claim']['status']),
                         ('原实体奖', 'PHYSICAL', 'PENDING'))
        payload = {'details': self.details, 'expected_details': {}}
        self.assertEqual(stranger_client.get(path).status_code, 404)
        self.assertEqual(stranger_client.patch(path, payload, format='json').status_code, 404)
        self.assertEqual(boss.get(path).data['data'], won['claim'])
        pending_replay = boss.post(self.lottery, self.body, format='json')
        self.assertEqual(pending_replay.status_code, 200, pending_replay.data)
        self.assertEqual((pending_replay.data['data']['batch_id'], pending_replay.data['data']['id'],
                          pending_replay.data['data']['claim']), (won['batch_id'], won['id'], won['claim']))
        submitted = boss.patch(path, payload, format='json')
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(submitted.data['data'], {**won['claim'], 'details': self.details})
        self.assertEqual(boss.patch(path, payload, format='json').data, submitted.data)
        replay = boss.post(self.lottery, self.body, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual((replay.data['data']['batch_id'], replay.data['data']['id'], replay.data['data']['claim']),
                         (won['batch_id'], won['id'], submitted.data['data']))
        new_draw = boss.post(self.lottery, {**self.body, 'client_request_id': 'disabled-new-draw'}, format='json')
        self.assertEqual(new_draw.status_code, 400, new_draw.data)
        self.assertEqual(boss.get('/api/club/claims/').data['data'], [submitted.data['data']])
        self.assert_original_book(left, owner, claim_id)
        with store_context(left):
            coupons = UserCoupon.objects.filter(account=owner).values_list('pk', 'coupon_id', 'status', 'order_id', 'used_at')
            self.assertEqual(list(coupons), [(owned_coupon.pk, old_coupon.pk, 'UNUSED', None, None)])
            old_coupon.refresh_from_db()
            self.assertEqual(old_coupon.claimed_qty, 1)

        other, neighbor, other_won = self.award(right, 'xa.esports.club', '邻店同号奖')
        self.assertEqual((other.pk, other_won['id'], other_won['claim']['id']), (owner.pk, won['id'], claim_id))
        neighbor_replay = neighbor.post(self.lottery, self.body, format='json')
        self.assertEqual(neighbor_replay.status_code, 200, neighbor_replay.data)
        self.assertEqual(neighbor_replay.data['data']['claim'], other_won['claim'])
        self.assertEqual(neighbor.get(path).data['data'], other_won['claim'])
        for outsider, scope in ((neighbor, 'sl.esports.club'), (boss, 'xa.esports.club')):
            self.assertEqual(outsider.get(path, HTTP_HOST=scope).status_code, 401)
            self.assertEqual(outsider.patch(path, payload, format='json', HTTP_HOST=scope).status_code, 401)
        self.assertEqual(neighbor.post(self.lottery, self.body, format='json', HTTP_HOST='sl.esports.club').status_code, 401)

        process = f'/api/admin/club-claims/{claim_id}/process/'
        delivery = {'status': 'COMPLETED', 'expected_status': 'PENDING', 'expected_details': self.details,
                    'note': '隔离测试交付凭证'}
        delivered = staff.post(process, delivery, format='json')
        self.assertEqual(delivered.status_code, 200, delivered.data)
        self.assertEqual(delivered.data['data']['status'], 'COMPLETED')
        self.assertEqual(staff.post(process, delivery, format='json').data, delivered.data)
        self.assertEqual(boss.get(path).data['data'], delivered.data['data'])
        self.assert_original_book(left, owner, claim_id)
        self.assert_original_book(right, other, claim_id)

    def test_pending_old_cycle_claim_cannot_be_edited_by_rejoined_boss(self):
        store = resolve_store()
        owner, boss, won = self.award(store, 'sl.esports.club', '原周期实体奖')
        path = f"/api/club/claims/{won['claim']['id']}/"
        with store_context(store):
            RewardItem.objects.update(is_active=False)
            # Keep a pending historical row to exercise the API independently of retirement cleanup.
            ClubAccount.objects.filter(pk=owner.pk).update(business_cycle=2)
            owner.refresh_from_db()
            rejoined = self.client_for(owner, 'sl.esports.club')

        self.assertEqual(boss.get(path).status_code, 401)
        self.assertEqual(rejoined.get(path).data['data'], won['claim'])
        for desired in (self.details, {}):
            refused = rejoined.patch(path, {'details': desired}, format='json')
            self.assertEqual((refused.status_code, refused.data.get('errorCode')),
                             (409, 'CLAIM_CYCLE_CHANGED'), refused.data)
        stale_draw = rejoined.post(self.lottery, self.body, format='json')
        self.assertEqual(stale_draw.status_code, 400, stale_draw.data)
        self.assertEqual(rejoined.get(path).data['data'], won['claim'])
        self.assert_original_book(store, owner, won['claim']['id'])

    def test_conflicting_draw_cycle_batch_or_request_key_requires_review(self):
        store = resolve_store()
        owner, boss, won = self.award(store, 'sl.esports.club', '周期凭证冲突奖')
        claim_id = won['claim']['id']
        path = f'/api/club/claims/{claim_id}/'

        def assert_review(client):
            refused = client.patch(path, {'details': self.details}, format='json')
            self.assertEqual((refused.status_code, refused.data.get('errorCode')),
                             (409, 'CLAIM_RECEIPT_REVIEW'), refused.data)
            self.assertEqual(client.get(path).data['data'], won['claim'])

        with store_context(store):
            batch = LotteryBatch.objects.get()
            draw = LotteryDraw.objects.get(claim_id=claim_id)
            LotteryBatch.objects.filter(pk=batch.pk).update(request_fingerprint='0' * 64)
        assert_review(boss)
        with store_context(store):
            LotteryBatch.objects.filter(pk=batch.pk).update(request_fingerprint=batch.request_fingerprint)
            ClubAccount.objects.filter(pk=owner.pk).update(business_cycle=2)
            owner.refresh_from_db()
            rejoined = self.client_for(owner, 'sl.esports.club')
            LotteryDraw.objects.filter(pk=draw.pk).update(business_cycle=2)

        assert_review(rejoined)
        with store_context(store):
            LotteryBatch.objects.filter(pk=batch.pk).update(business_cycle=2)
        assert_review(rejoined)
        with store_context(store):
            # The batch, draw and claim can agree on the wrong cycle and still contradict the original debit.
            wrong_key = f"draw:{owner.pk}:2:{self.body['client_request_id']}"
            LotteryBatch.objects.filter(pk=batch.pk).update(event_key=wrong_key)
            LotteryDraw.objects.filter(pk=draw.pk).update(event_key=wrong_key)
            RewardClaim.objects.filter(pk=claim_id).update(event_key=wrong_key)
        assert_review(rejoined)
        with store_context(store):
            self.assertEqual(RewardClaim.objects.get(pk=claim_id).details, {})
            self.assertEqual(RewardItem.objects.get(code='physical-prize').stock, 1)
            self.assertEqual(PointLedger.objects.get(kind='LOTTERY_COST').event_key, draw.event_key)

    def test_unbatched_single_requires_no_batch_with_the_original_request_key(self):
        store = resolve_store()
        owner, boss, won = self.award(store, 'sl.esports.club', '旧单抽实体奖')
        claim_id = won['claim']['id']
        path = f'/api/club/claims/{claim_id}/'
        with store_context(store):
            LotteryDraw.objects.filter(claim_id=claim_id).update(batch=None)
        detached = boss.patch(path, {'details': self.details}, format='json')
        self.assertEqual((detached.status_code, detached.data.get('errorCode')),
                         (409, 'CLAIM_RECEIPT_REVIEW'), detached.data)
        self.assertEqual(boss.get(path).data['data'], won['claim'])
        with store_context(store):
            # Model a genuine pre-batch draw using the original single-draw debit and entitlement.
            LotteryBatch.objects.get(pk=won['batch_id']).delete()
        accepted = boss.patch(path, {'details': self.details}, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)
        with store_context(store):
            ClubAccount.objects.filter(pk=owner.pk).update(business_cycle=2)
            owner.refresh_from_db()
            LotteryDraw.objects.filter(claim_id=claim_id).update(business_cycle=2)
            rejoined = self.client_for(owner, 'sl.esports.club')
        refused = rejoined.patch(path, {'details': {'recipient': '新周期收件人'}}, format='json')
        self.assertEqual((refused.status_code, refused.data.get('errorCode')),
                         (409, 'CLAIM_RECEIPT_REVIEW'), refused.data)
        self.assertEqual(rejoined.get(path).data['data'], accepted.data['data'])

    def assert_receipt_review_preserves_history(self, boss, path):
        before = boss.get(path)
        self.assertEqual(before.status_code, 200, before.data)
        refused = boss.patch(path, {'details': self.details}, format='json')
        self.assertEqual((refused.status_code, refused.data.get('errorCode')),
                         (409, 'CLAIM_RECEIPT_REVIEW'), refused.data)
        self.assertEqual(boss.get(path).data, before.data)

    def test_draw_claim_with_redemption_source_requires_review(self):
        store = resolve_store()
        owner, boss, won = self.award(store, 'sl.esports.club', '来源冲突实体奖')
        claim_id = won['claim']['id']
        path = f'/api/club/claims/{claim_id}/'
        with store_context(store):
            RewardClaim.objects.filter(pk=claim_id).update(source='REDEMPTION')
        self.assert_receipt_review_preserves_history(boss, path)
        self.assert_original_book(store, owner, claim_id, source='REDEMPTION')
        with store_context(store):
            RewardClaim.objects.filter(pk=claim_id).update(source='LOTTERY')
        resumed = boss.patch(path, {'details': self.details}, format='json')
        self.assertEqual(resumed.status_code, 200, resumed.data)
        self.assert_original_book(store, owner, claim_id)

        with store_context(store):
            shop_reward = RewardItem.objects.create(code='ordinary-physical', name='普通兑换商品', kind='PHYSICAL',
                                                    in_shop=True, is_active=True, point_cost=1, stock=1)
        redeemed = boss.post('/api/club/redeem/', {
            'reward_id': shop_reward.pk, 'client_request_id': 'ordinary-physical-35',
        }, format='json')
        self.assertEqual(redeemed.status_code, 200, redeemed.data)
        redemption_id = redeemed.data['data']['id']
        self.assertEqual(redeemed.data['data']['source'], 'REDEMPTION')
        with store_context(store):
            self.assertFalse(LotteryDraw.objects.filter(claim_id=redemption_id).exists())
        edited = boss.patch(f'/api/club/claims/{redemption_id}/', {'details': self.details}, format='json')
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(edited.data['data']['details'], self.details)

    def test_batch_total_inconsistent_with_original_debit_requires_review(self):
        store = resolve_store()
        owner, boss, won = self.award(store, 'sl.esports.club', '扣分冲突实体奖')
        claim_id = won['claim']['id']
        path = f'/api/club/claims/{claim_id}/'
        with store_context(store):
            batch = LotteryBatch.objects.get(pk=won['batch_id'])
            LotteryBatch.objects.filter(pk=batch.pk).update(total_point_cost=batch.total_point_cost + 1)
        self.assert_receipt_review_preserves_history(boss, path)
        self.assert_original_book(store, owner, claim_id)
        with store_context(store):
            self.assertEqual(LotteryBatch.objects.get(pk=batch.pk).total_point_cost, 11)
            LotteryBatch.objects.filter(pk=batch.pk).update(total_point_cost=batch.total_point_cost)
        resumed = boss.patch(path, {'details': self.details}, format='json')
        self.assertEqual(resumed.status_code, 200, resumed.data)
        self.assert_original_book(store, owner, claim_id)

    def test_pending_draw_with_points_snapshot_requires_review(self):
        store = resolve_store()
        owner, boss, won = self.award(store, 'sl.esports.club', '类型冲突实体奖')
        claim_id = won['claim']['id']
        path = f'/api/club/claims/{claim_id}/'
        with store_context(store):
            RewardClaim.objects.filter(pk=claim_id).update(kind_snapshot='POINTS')
        self.assert_receipt_review_preserves_history(boss, path)
        self.assert_original_book(store, owner, claim_id)
        with store_context(store):
            self.assertEqual(RewardClaim.objects.get(pk=claim_id).kind_snapshot, 'POINTS')
            RewardClaim.objects.filter(pk=claim_id).update(kind_snapshot='PHYSICAL')
            RewardItem.objects.filter(pk=won['claim']['reward']).update(kind='POINTS', point_value=1)
        resumed = boss.patch(path, {'details': self.details}, format='json')
        self.assertEqual(resumed.status_code, 200, resumed.data)
        self.assertEqual(resumed.data['data']['kind_snapshot'], 'PHYSICAL')
        self.assert_original_book(store, owner, claim_id)

        issued = boss.post(self.lottery, {**self.body, 'client_request_id': 'real-points-35'}, format='json')
        self.assertEqual(issued.status_code, 200, issued.data)
        points_claim = issued.data['data']['claim']
        self.assertEqual((points_claim['kind_snapshot'], points_claim['status']), ('POINTS', 'COMPLETED'))
        points_path = f"/api/club/claims/{points_claim['id']}/"
        denied = boss.patch(points_path, {'details': self.details}, format='json')
        self.assertEqual((denied.status_code, denied.data.get('errorCode')),
                         (409, 'CLAIM_NOT_EDITABLE'), denied.data)
        self.assertEqual(boss.get(points_path).data['data'], points_claim)
        with store_context(store):
            self.assertEqual(list(PointLedger.objects.filter(kind='LOTTERY_AWARD').values_list(
                'amount', 'balance_after')), [(100, 3100)])

    def test_recovery_after_authentication_revokes_pending_details_write(self):
        store = resolve_store()
        owner, boss, won = self.award(
            store, 'sl.esports.club', '会话恢复测试奖',
            phone='13800009951', is_phone_verified=True, password='original-test-password')
        path = f"/api/club/claims/{won['claim']['id']}/"
        with store_context(store), patch('users.boss_password_recovery.send_verification_code') as sms:
            nonce = request_sms(owner.phone)
            deliver_sms(nonce)
            code = sms.call_args.args[1]
        authorize = IsPointsMember.has_permission

        def recover_after_authorization(permission, request, view):
            allowed = authorize(permission, request, view)
            self.assertTrue(allowed)
            self.assertTrue(reset_password(nonce, code, None, 'recovered-test-password'))
            return allowed

        with patch.object(IsPointsMember, 'has_permission', recover_after_authorization):
            rejected = boss.patch(path, {'details': self.details}, format='json')
        self.assertEqual(rejected.status_code, 401, rejected.data)
        with store_context(store):
            owner.refresh_from_db()
            self.assertEqual((owner.business_cycle, owner.boss_session_generation), (1, 1))
            self.assertTrue(owner.check_password('recovered-test-password'))
            self.assertEqual(RewardClaim.objects.get().details, {})
            fresh = self.client_for(owner, 'sl.esports.club')
        for field, status in (('is_active', 401), ('can_login', 401), ('can_view', 403)):
            with self.subTest(field=field):
                def revoke_after_authorization(permission, request, view):
                    allowed = authorize(permission, request, view)
                    self.assertTrue(allowed)
                    ClubAccount.objects.filter(pk=owner.pk).update(**{field: False})
                    return allowed

                with patch.object(IsPointsMember, 'has_permission', revoke_after_authorization):
                    denied = fresh.patch(path, {'details': self.details}, format='json')
                self.assertEqual(denied.status_code, status, denied.data)
                with store_context(store):
                    self.assertEqual(RewardClaim.objects.get().details, {})
                    ClubAccount.objects.filter(pk=owner.pk).update(**{field: True})
        self.assertEqual(fresh.patch(path, {'details': self.details}, format='json').status_code, 200)
        self.assert_original_book(store, owner, won['claim']['id'])

    def test_retirement_clears_points_and_keeps_original_cancelled_claim(self):
        left, right = resolve_store(), xinan_store()
        owner, boss, won = self.award(left, 'sl.esports.club', '退店后原取消权益')
        other, neighbor, other_won = self.award(right, 'xa.esports.club', '邻店保留权益')
        claim_id = won['claim']['id']
        other_claim_id = other_won['claim']['id']
        self.assertEqual((other.pk, other_won['id'], other_claim_id), (owner.pk, won['id'], claim_id))
        path = f'/api/club/claims/{claim_id}/'
        submitted = boss.patch(path, {'details': self.details}, format='json')
        self.assertEqual(submitted.status_code, 200, submitted.data)
        with store_context(left):
            operator = self.officer('user:retire')
            preview = preview_retirement(owner, operator)
            self.assertTrue(preview['can_retire'], preview)
            self.assertEqual(preview['facts']['points'], 4000)
            self.assertEqual(preview['facts']['undelivered_claims'][0]['id'], claim_id)
            retired = retire(owner, operator, '隔离测试退店', preview['confirmation_token'])
            self.assertEqual((retired.business_cycle, retired.license_membership_active), (2, False))
            rejoined = self.client_for(retired, 'sl.esports.club')

        self.assertEqual(boss.get(path).status_code, 401)
        historical = rejoined.get(path)
        self.assertEqual(historical.status_code, 200, historical.data)
        saved = historical.data['data']
        self.assertEqual((saved['id'], saved['status'], saved['details'], saved['points_returned']),
                         (claim_id, 'CANCELLED', self.details, False))
        new_details = rejoined.patch(path, {'details': {'recipient': '新周期收件人'}}, format='json')
        self.assertEqual((new_details.status_code, new_details.data.get('errorCode')),
                         (409, 'CLAIM_CYCLE_CHANGED'), new_details.data)
        self.assertEqual(rejoined.get(path).data['data'], saved)
        with store_context(left):
            self.assertEqual(MemberProfile.objects.get(account=owner).points_balance, 0)
            self.assertEqual(list(PointLedger.objects.order_by('pk').values_list(
                'kind', 'amount', 'balance_after')), [
                    ('MANUAL', 5000, 5000), ('LOTTERY_COST', -1000, 4000), ('RETIREMENT', -4000, 0)])
            self.assertEqual(RewardItem.objects.get(code='physical-prize').stock, 1)
            self.assertFalse(Transaction.objects.exists())
        other_history = neighbor.get(f'/api/club/claims/{other_claim_id}/')
        self.assertEqual(other_history.status_code, 200, other_history.data)
        self.assertEqual(other_history.data['data'], other_won['claim'])
        self.assert_original_book(right, other, other_claim_id)
