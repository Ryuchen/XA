import hashlib
import uuid
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from club_accounts.channels_middleware import get_account_context
from club_accounts.models import ClubAccount, LegacyAccountMap, OtpCredential, WechatIdentity
from club_accounts.otp import encrypt_secret, hotp, recovery_hash
from club_accounts.tokens import issue_account_tokens
from orders.consumers import current_socket_account
from stores.context import store_context
from stores.models import Store
from users.sms_transport import SmsUnavailable
from users.tasks import deliver_boss_recovery_sms
from users.web_login_models import BossPasswordRecoveryChallenge as Challenge, WebLoginSession


START = '/api/users/boss-password-recovery/sms/'
RESET = '/api/users/boss-password-recovery/'
PHONE, OLD, NEW = '13800009951', 'original-test-password', 'new-test-password'
SECRET, BACKUP = 'JBSWY3DPEHPK3PXP', '0011AABB-CCDD2233'


def boss(username='recover-boss', phone=PHONE, **changes):
    fields = {'account_type': 'BOSS', 'is_phone_verified': True, 'phone': phone, **changes}
    return ClubAccount.objects.create_account(username=username, password=OLD, **fields)


def enroll(account):
    return OtpCredential.objects.create(account=account, secret_ciphertext=encrypt_secret(SECRET),
                                        recovery_hashes=[recovery_hash(BACKUP)])


class RecoveryApi:
    store_alias = 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default'
    databases = {'default', store_alias}

    def setUp(self):
        super().setUp()
        if settings.ISOLATED_CONTROL_PLANE:
            store, _ = Store.objects.update_or_create(slug='shenglang', defaults={
                'name': '声浪测试店', 'database_alias': self.store_alias,
                'status': Store.Status.ACTIVE, 'initialized_at': timezone.now(),
            })
            self.enterContext(store_context(store))
        self.client = APIClient(HTTP_HOST='sl.esports.club')
        self.account = boss()
        self.assertEqual(self.account._state.db, self.store_alias)
        self.sender = self.enterContext(patch('users.boss_password_recovery.send_verification_code'))
        self.queue = self.enterContext(patch.object(deliver_boss_recovery_sms, 'delay',
                                                    side_effect=deliver_boss_recovery_sms.run))

    def start(self, phone=PHONE, *, client=None, using=None):
        with TestCase.captureOnCommitCallbacks(using=using or self.store_alias, execute=True):
            response = (client or self.client).post(START, {'phone': phone}, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        nonce = response.data['data']['smsChallenge']
        self.assertEqual(str(uuid.UUID(nonce)), nonce)
        self.assertEqual(response.data, {'code': 0, 'msg': '请留意本机短信，稍后可重新申请。', 'data': {
            'smsChallenge': nonce, 'retryAfter': 60, 'expiresIn': 300}})
        return nonce

    def finish(self, nonce, code, *, client=None, **extra):
        return (client or self.client).post(RESET, {
            'smsChallenge': nonce, 'smsCode': code, 'password': NEW, **extra,
        }, format='json')

    def sms(self):
        nonce = self.start()
        return nonce, self.sender.call_args.args[1]

    def assert_denied(self, result):
        self.assertEqual(result.status_code, 400, result.data)
        self.assertEqual(result.data['errorCode'], 'BOSS_RECOVERY_INVALID')
        self.assertNotIn('data', result.data)


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class BossRecoveryTests(RecoveryApi, TestCase):
    def test_reset_only_mapped_owner_password_and_revoke_old_access_refresh_and_socket(self):
        account = self.account
        legacy = get_user_model().objects.create_user(username=account.username, password=OLD, role='CUSTOMER')
        LegacyAccountMap.objects.create(account=account, legacy_user_id=legacy.pk, legacy_role=legacy.role)
        other = boss('other', '13900009951')
        other_tokens = issue_account_tokens(other, auth_method='password_sms')
        access, refresh = issue_account_tokens(account, auth_method='password_sms')
        old_format = RefreshToken(refresh)
        del old_format['boss_session_generation']
        self.assertEqual(self.client.post('/api/users/refresh/', {'refresh': str(old_format)}).status_code, 200)
        socket_claims = get_account_context.func(access, 'shenglang')[2]
        self.assertEqual(current_socket_account.func(socket_claims).pk, account.pk)

        nonce, code = self.sms()
        self.assertEqual(self.finish(nonce, code, password='short').status_code, 400)
        response = self.finish(nonce, code)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn('data', response.data)
        self.assert_denied(self.finish(nonce, code))
        account.refresh_from_db()
        legacy.refresh_from_db()
        self.assertTrue(account.check_password(NEW) and legacy.check_password(NEW))
        self.assertFalse(account.check_password(OLD) or legacy.check_password(OLD))
        self.assertEqual((account.boss_session_generation, account.business_cycle), (1, 1))
        self.assertTrue(Challenge.objects.get(nonce=nonce).consumed)
        self.assertEqual(self.client.get('/api/users/me/', HTTP_AUTHORIZATION='Bearer '+access).status_code, 401)
        for token in (refresh, str(old_format)):
            self.assertEqual(self.client.post('/api/users/refresh/', {'refresh': token}).status_code, 401)
        self.assertIsNone(current_socket_account.func(socket_claims))
        self.assertTrue(other.check_password(OLD))
        self.assertEqual(self.client.post('/api/users/refresh/', {'refresh': other_tokens[1]}).status_code, 200)

        login = {'audience': 'boss', 'username': account.username}
        self.assertEqual(self.client.post('/api/users/password-login/', {**login, 'password': OLD}).data['code'], 400)
        with patch('users.password_login.send_verification_code') as login_sms:
            login['password'] = NEW
            second = self.client.post('/api/users/password-login/', login, format='json').data['data']
            self.assertTrue(second['requiresSms'])
            final = self.client.post('/api/users/password-login/', {**login, 'smsChallenge': second['smsChallenge'],
                'smsCode': login_sms.call_args.args[1]}, format='json').data['data']
        fresh_claims = get_account_context.func(final['token'], 'shenglang')[2]
        self.assertEqual(fresh_claims['boss_session_generation'], 1)
        self.assertEqual(current_socket_account.func(fresh_claims).pk, account.pk)

    def test_stale_profile_save_and_pending_login_cannot_restore_old_password(self):
        stale = ClubAccount.objects.get(pk=self.account.pk)
        request = {'audience': 'boss', 'username': stale.username, 'password': OLD}
        with patch('users.password_login.send_verification_code') as login_sms:
            login_challenge = self.client.post('/api/users/password-login/', request, format='json').data['data']
        self.assertEqual(self.finish(*self.sms()).status_code, 200)
        stale.nickname = '资料修改'
        stale.save()
        stale.save(update_fields=['password'])
        self.account.refresh_from_db()
        self.assertTrue(self.account.check_password(NEW))
        stale_login = self.client.post('/api/users/password-login/', {**request,
            'smsChallenge': login_challenge['smsChallenge'], 'smsCode': login_sms.call_args.args[1]}, format='json')
        self.assertEqual(stale_login.data['code'], 400)
        self.assertNotIn('data', stale_login.data)

    def test_totp_required_and_consumed_once_without_unbinding(self):
        cred = enroll(self.account)
        old_access, old_refresh = issue_account_tokens(self.account, otp_verified=True, auth_method='password_otp')
        nonce, code = self.sms()
        self.assert_denied(self.finish(nonce, code))
        token = hotp(SECRET, int(timezone.now().timestamp()) // 30)
        self.assertEqual(self.finish(nonce, code, otpCode=token).status_code, 200)
        cred.refresh_from_db()
        self.assertGreaterEqual(cred.last_counter, 0)
        self.assertEqual(cred.recovery_hashes, [recovery_hash(BACKUP)])
        self.assertEqual(self.client.get('/api/users/me/', HTTP_AUTHORIZATION='Bearer '+old_access).status_code, 401)
        self.assertEqual(self.client.post('/api/users/refresh/', {'refresh': old_refresh}).status_code, 401)
        login = self.client.post('/api/users/password-login/', {'audience': 'boss', 'username': self.account.username,
                                 'password': NEW}, format='json').data['data']
        self.assertTrue(login['requiresOTP'])
        self.assertFalse(login['requiresOTPSetup'])
        Challenge.objects.update(requested_at=timezone.now()-timedelta(minutes=6))
        self.assert_denied(self.finish(*self.sms(), otpCode=token))

    def test_backup_code_survives_wrong_sms_and_rolls_back_with_password_write(self):
        cred = enroll(self.account)
        user = get_user_model().objects.create_user(username=self.account.username, password=OLD, role='CUSTOMER')
        LegacyAccountMap.objects.create(account=self.account, legacy_user_id=user.pk, legacy_role=user.role)
        nonce, code = self.sms()
        wrong = '111111' if code != '111111' else '222222'
        self.assert_denied(self.finish(nonce, wrong, otpCode=BACKUP))
        with patch.object(get_user_model(), 'save', side_effect=IntegrityError('synthetic write failure')):
            with self.assertRaises(IntegrityError):
                self.finish(nonce, code, otpCode=BACKUP)
        self.account.refresh_from_db()
        cred.refresh_from_db()
        row = Challenge.objects.get(nonce=nonce)
        self.assertEqual((row.consumed, row.attempts, self.account.boss_session_generation), (False, 1, 0))
        self.assertTrue(self.account.check_password(OLD))
        self.assertEqual(cred.recovery_hashes, [recovery_hash(BACKUP)])
        self.assertEqual(self.finish(nonce, code, otpCode=BACKUP).status_code, 200)
        cred.refresh_from_db()
        self.assertEqual(cred.recovery_hashes, [])
        Challenge.objects.update(requested_at=timezone.now()-timedelta(minutes=6))
        self.assert_denied(self.finish(*self.sms(), otpCode=BACKUP))

    def test_unknown_ambiguous_disabled_unverified_and_other_roles_have_identical_receipts(self):
        numbers = ['13800009952', '13800009953', '13800009954', '13800009955', '13800009956', '13800009957']
        for index, flags in enumerate(({'can_login': False}, {'is_active': False}, {'is_phone_verified': False},
                                      {'account_type': 'PROVIDER'}, {'account_type': 'STAFF'})):
            boss('ineligible-'+str(index), numbers[index], **flags)
        duplicate = boss('duplicate', PHONE)
        for phone in [PHONE, *numbers]:
            with self.subTest(phone=phone):
                nonce = self.start(phone)
                self.assertEqual(self.start(phone), nonce)
                self.assert_denied(self.finish(nonce, '000000'))
        self.sender.assert_not_called()
        self.assertEqual(self.queue.call_count, len(numbers)+1)
        self.assertEqual(ClubAccount.objects.filter(account_type='BOSS', phone=PHONE).count(), 2)
        self.assertTrue(duplicate.check_password(OLD))

    def test_resends_unknown_transport_expiry_and_five_attempts(self):
        self.sender.side_effect = SmsUnavailable('synthetic unconfirmed transport')
        nonce, code = self.sms()
        self.assertEqual(self.start(), nonce)
        deliver_boss_recovery_sms.run(nonce)
        self.sender.assert_called_once()
        wrong = '000000' if code != '000000' else '111111'
        for _ in range(5):
            self.assert_denied(self.finish(nonce, wrong))
        self.assert_denied(self.finish(nonce, code))
        self.assertEqual(Challenge.objects.get(nonce=nonce).attempts, 5)
        Challenge.objects.update(requested_at=timezone.now()-timedelta(seconds=61))
        self.assertEqual(self.start(), nonce)
        Challenge.objects.update(requested_at=timezone.now()-timedelta(minutes=6))
        self.sender.side_effect = None
        fresh, fresh_code = self.sms()
        self.assertNotEqual(fresh, nonce)
        self.assert_denied(self.finish(nonce, code))
        Challenge.objects.update(requested_at=timezone.now()-timedelta(minutes=6))
        self.assert_denied(self.finish(fresh, fresh_code))

    def test_delayed_delivery_rechecks_account_and_admin_host_has_no_entry(self):
        self.queue.side_effect = None
        nonce = self.start()
        self.sender.assert_not_called()
        self.queue.assert_called_once_with(nonce)
        self.assertEqual(Challenge.objects.get(nonce=nonce).sms_hash, '')
        self.account.can_login = False
        self.account.save(update_fields=['can_login'])
        deliver_boss_recovery_sms.run(nonce)
        self.sender.assert_not_called()
        self.assertEqual(Challenge.objects.get(nonce=nonce).sms_hash, '')
        response = APIClient(HTTP_HOST='admin.esports.club').post(START, {'phone': PHONE}, format='json')
        self.assertGreaterEqual(response.status_code, 400)
        self.queue.assert_called_once()

    def test_edited_number_needs_fresh_owner_sms_before_it_can_be_used_for_recovery(self):
        from console.serializers import AdminUserSerializer
        old_nonce, old_code = self.sms()
        new_phone = '13800009958'
        editor = AdminUserSerializer(self.account, data={'phone': new_phone, 'is_phone_verified': True}, partial=True)
        self.assertTrue(editor.is_valid(), editor.errors)
        editor.save()
        self.account.refresh_from_db()
        self.assertIsNone(self.account.boss_verified_phone_version)
        self.assert_denied(self.finish(old_nonce, old_code))
        self.start(new_phone)
        self.sender.assert_called_once()
        login = {'audience': 'boss', 'username': self.account.username, 'password': OLD}
        with patch('users.password_login.send_verification_code') as login_sms:
            challenge = self.client.post('/api/users/password-login/', login, format='json').data['data']
            login_phone, code = login_sms.call_args.args
            self.assertEqual(login_phone, new_phone)
            authenticated = self.client.post('/api/users/password-login/', {**login,
                'smsChallenge': challenge['smsChallenge'], 'smsCode': code}, format='json')
            self.assertIn('token', authenticated.data['data'])
        self.account.refresh_from_db()
        self.assertIsNotNone(self.account.boss_verified_phone_version)
        Challenge.objects.update(requested_at=timezone.now()-timedelta(minutes=6))
        fresh = self.start(new_phone)
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(self.finish(fresh, self.sender.call_args.args[1]).status_code, 200)

    def test_changed_membership_password_phone_and_factor_reject_outstanding_proofs(self):
        for case in ('freeze', 'retire', 'cycle', 'password', 'unverify', 'replace-phone', 'away-and-back',
                     'late-otp', 'removed-otp', 'replaced-otp'):
            with self.subTest(case=case):
                index = Challenge.objects.count()
                phone = str(13900010000 + index)
                owner = boss('changed-'+case, phone)
                if case in ('removed-otp', 'replaced-otp'):
                    cred = enroll(owner)
                nonce, code = self.start(phone), self.sender.call_args.args[1]
                if case in ('freeze', 'retire', 'cycle'):
                    changes = {'freeze': {'can_login': False}, 'retire': {'license_membership_active': False},
                               'cycle': {'business_cycle': 2}}[case]
                    ClubAccount.objects.filter(pk=owner.pk).update(**changes)
                elif case == 'password':
                    owner.set_password('separate-password-change')
                    owner.save(update_fields=['password'])
                elif case == 'unverify':
                    owner.is_phone_verified = False
                    owner.save(update_fields=['is_phone_verified'])
                elif case in ('replace-phone', 'away-and-back'):
                    owner.phone = '13700009951'
                    owner.save(update_fields=['phone'])
                    if case == 'away-and-back':
                        owner.phone = phone
                        owner.save(update_fields=['phone'])
                    else:
                        boss('new-phone-owner', phone)
                elif case == 'late-otp':
                    enroll(owner)
                elif case == 'removed-otp':
                    cred.delete()
                else:
                    OtpCredential.objects.filter(pk=cred.pk).update(version=uuid.uuid4())
                self.assert_denied(self.finish(nonce, code, otpCode=BACKUP))
                owner.refresh_from_db()
                self.assertFalse(owner.check_password(NEW))
                self.assertFalse(Challenge.objects.get(nonce=nonce).consumed)

    @override_settings(WECHAT_H5_APPID='test-recover-app', WECHAT_H5_SECRET='test-h5-secret',
                       WECHAT_H5_ALLOWED_ORIGINS=['https://sl.esports.club'])
    def test_recovery_expires_confirmed_h5_and_pending_authenticated_bind(self):
        account = self.account
        account.is_openid_bound = True
        account.save(update_fields=['is_openid_bound'])
        identity = WechatIdentity.objects.create(account=account, channel='OFFICIAL_H5',
            appid='test-recover-app', openid='synthetic-recovery-openid')
        poll_secret = 'synthetic-browser-proof'
        ticket = WebLoginSession.objects.create(poll_token_hash=hashlib.sha256(poll_secret.encode()).hexdigest(),
            audience='boss', confirmed_account=account, expected_business_cycle=1, wechat_openid=identity.openid,
            expires_at=timezone.now()+timedelta(minutes=5))
        args = {'ticket': str(ticket.pk), 'poll_token': poll_secret}
        before = self.client.get('/api/users/h5-login/status/', args).data['data']
        self.assertEqual(before['status'], 'CONFIRMED')
        start = self.client.post('/api/users/h5-login/start/', {'audience': 'boss', 'purpose': 'bind_wechat',
            'return_origin': 'https://sl.esports.club'}, format='json', HTTP_AUTHORIZATION='Bearer '+before['token'])
        self.assertEqual(start.status_code, 200, start.data)
        flow = start.data['data']
        state = parse_qs(urlsplit(flow['authorization_url']).query)['state'][0]
        self.assertEqual(self.finish(*self.sms()).status_code, 200)
        self.assertEqual(self.client.get('/api/users/h5-login/status/', args).data['data'], {'status': 'EXPIRED'})
        self.assertEqual(self.client.post('/api/users/refresh/', {'refresh': before['refreshToken']}).status_code, 401)
        with patch('users.h5_login.exchange_code', return_value={'openid': 'test-new-id', 'unionid': ''}):
            self.client.get('/api/users/h5-login/callback/', {'state': state, 'code': 'synthetic'})
        self.assertFalse(WechatIdentity.objects.filter(openid='test-new-id').exists())
        self.assertIsNone(WebLoginSession.objects.get(ticket=flow['ticket']).confirmed_account_id)


@skipUnless('store_b' in settings.DATABASES, 'requires two isolated store databases')
@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class BossRecoveryStoreTests(RecoveryApi, TestCase):
    databases = RecoveryApi.databases | ({'store_b'} & settings.DATABASES.keys())

    def test_delivery_task_uses_its_store_header(self):
        from stores.tests_hosts import xinan_store
        xinan_store()
        self.queue.side_effect = None
        nonce = self.start()
        deliver_boss_recovery_sms.apply(args=[nonce], headers={'store_slug': 'xinan'}, throw=True)
        self.sender.assert_not_called()
        deliver_boss_recovery_sms.apply(args=[nonce], headers={'store_slug': 'shenglang'}, throw=True)
        self.sender.assert_called_once()
        self.assertEqual(self.sender.call_args.args[0], PHONE)

    def test_same_id_and_phone_in_two_stores_cannot_redeem_each_others_challenges(self):
        from stores.tests_hosts import xinan_store
        store = xinan_store()
        with store_context(store):
            other_owner = boss(pk=self.account.pk)
        self.assertEqual(other_owner._state.db, 'store_b')
        self.assertEqual(self.account.pk, other_owner.pk)
        other = APIClient(HTTP_HOST='xa.esports.club')
        a_nonce, a_code = self.sms()
        b_nonce = self.start(client=other, using='store_b')
        b_code = self.sender.call_args.args[1]
        self.assertNotEqual(a_nonce, b_nonce)
        self.assert_denied(self.finish(a_nonce, a_code, client=other))
        self.assert_denied(self.finish(b_nonce, b_code))
        self.assertEqual(self.client.post(START+'?store=xinan', {'phone': PHONE}).status_code, 400)
        self.assertEqual(self.finish(a_nonce, a_code).status_code, 200)
        with store_context(store):
            other_owner.refresh_from_db()
            self.assertTrue(other_owner.check_password(OLD))
            self.assertEqual(other_owner.boss_session_generation, 0)
        self.assertEqual(self.finish(b_nonce, b_code, client=other).status_code, 200)
