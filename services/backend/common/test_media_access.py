"""私有媒体读取判定的行为基线。

这些规则原来堆在 `common/private_media.py` 的一个长分派里，第 10 轮按 app 拆开后
需要逐条钉住「什么账号能看什么材料」。用桩对象直接调用判定函数，不建库；
需要后台权限点的分支把 `console.permissions` 的判定打桩。
"""
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from club_accounts.models import ClubAccount
from common.media_access import register_readers, registered_labels, reader_for
from common.private_media import PRIVATE_FIELDS, may_read

AccountType = ClubAccount.AccountType


def account(account_type=AccountType.PROVIDER, **overrides):
    base = dict(pk=7, account_type=account_type, AccountType=AccountType, is_active=True,
                can_login=True, can_view=True, license_membership_active=True, business_cycle=3)
    base.update(overrides)
    return SimpleNamespace(**base)


def stub(label, **fields):
    return SimpleNamespace(_meta=SimpleNamespace(label_lower=label), **fields)


def console_reply(permissions):
    def is_console(_account):
        return True

    def permissions_of(_account):
        return set(permissions)

    return is_console, permissions_of


def as_console(module, permissions):
    is_console, permissions_of = console_reply(permissions)
    return patch.multiple(module, is_console_account=is_console,
                          get_account_permissions=permissions_of)


class RegistryTest(SimpleTestCase):
    def test_every_private_field_label_is_registered(self):
        self.assertEqual(sorted(set(PRIVATE_FIELDS) - set(registered_labels())), [])

    def test_unregistered_label_is_denied_and_reader_not_called(self):
        self.assertIsNone(reader_for('orders.notalabel'))
        self.assertFalse(may_read(account(), stub('orders.notalabel')))

    def test_inactive_or_licence_lapsed_account_is_denied_before_any_reader(self):
        calls = []

        def reader(_account, _obj, _voice=None):
            calls.append(1)
            return True

        register_readers({'orders.testlabel': reader})
        try:
            self.assertFalse(may_read(account(is_active=False), stub('orders.testlabel')))
            self.assertFalse(may_read(account(can_login=False), stub('orders.testlabel')))
            self.assertFalse(may_read(account(license_membership_active=False), stub('orders.testlabel')))
            self.assertFalse(may_read(None, stub('orders.testlabel')))
            self.assertEqual(calls, [])
            self.assertTrue(may_read(account(), stub('orders.testlabel')))
            self.assertEqual(len(calls), 1)
        finally:
            from common.media_access import _READERS
            _READERS.pop('orders.testlabel', None)


class OrdersReaderTest(SimpleTestCase):
    def test_segment_report_image_is_owner_only(self):
        from orders.media_access import read_segment_report_image
        image = stub('orders.ordersegmentreportimage',
                     report=SimpleNamespace(segment=SimpleNamespace(provider_account_id=7)))
        self.assertTrue(read_segment_report_image(account(), image))
        other = stub('orders.ordersegmentreportimage',
                     report=SimpleNamespace(segment=SimpleNamespace(provider_account_id=9)))
        self.assertFalse(read_segment_report_image(account(), other))

    def test_segment_submission_provider_owner_or_console_report_reader(self):
        from orders.media_access import read_segment_report_submission
        submission = SimpleNamespace(report=SimpleNamespace(segment=SimpleNamespace(provider_account_id=7)))
        own = stub('orders.ordersegmentreportsubmission', report=submission.report)
        self.assertTrue(read_segment_report_submission(account(), own))
        other = stub('orders.ordersegmentreportsubmission')
        other.report = SimpleNamespace(segment=SimpleNamespace(provider_account_id=9))
        self.assertFalse(read_segment_report_submission(account(), other))
        import orders.media_access as module
        with as_console(module, {'report:view'}):
            self.assertTrue(read_segment_report_submission(account(AccountType.STAFF), other))
        with as_console(module, set()):
            self.assertFalse(read_segment_report_submission(account(AccountType.STAFF), other))

    def test_submission_image_reads_its_submission(self):
        from orders.media_access import read_segment_report_submission
        submission = SimpleNamespace(report=SimpleNamespace(segment=SimpleNamespace(provider_account_id=7)))
        image = stub('orders.ordersegmentsubmissionimage', submission=submission)
        self.assertTrue(read_segment_report_submission(account(), image))

    def test_participation_segment_provider_owner_or_console_report_reader(self):
        from orders.media_access import read_participation_segment
        segment = stub('orders.orderparticipationsegment', provider_account_id=7)
        self.assertTrue(read_participation_segment(account(), segment))
        self.assertFalse(read_participation_segment(account(), stub('orders.orderparticipationsegment', provider_account_id=9)))
        import orders.media_access as module
        with as_console(module, {'report:view'}):
            self.assertTrue(read_participation_segment(account(AccountType.STAFF), segment))

    def test_room_message_image_follows_room_role(self):
        from orders.media_access import read_room_message_image
        image = stub('orders.orderroommessageimage',
                     message=SimpleNamespace(author_id=11, room=SimpleNamespace(order='order')))
        with patch('orders.rooms.message_role', return_value='BOSS'):
            self.assertTrue(read_room_message_image(account(AccountType.BOSS), image))
        with patch('orders.rooms.message_role', return_value='FORMER_PROVIDER'):
            self.assertFalse(read_room_message_image(account(AccountType.PROVIDER, pk=12), image))
            self.assertTrue(read_room_message_image(account(AccountType.PROVIDER, pk=11), image))
        with patch('orders.rooms.message_role', return_value='OUTSIDER'):
            self.assertFalse(read_room_message_image(account(AccountType.PROVIDER), image))


class WalletReaderTest(SimpleTestCase):
    def test_report_owner_sees_own_and_console_needs_view_but_not_drafts(self):
        from wallet.media_access import read_provider_report
        own = stub('wallet.providerreport', provider_account_id=7, status='DRAFT')
        self.assertTrue(read_provider_report(account(), own))
        other = stub('wallet.providerreport', provider_account_id=9, status='DRAFT')
        self.assertFalse(read_provider_report(account(AccountType.PROVIDER, pk=12), other))
        approved = stub('wallet.providerreport', provider_account_id=9, status='APPROVED')
        self.assertFalse(read_provider_report(account(AccountType.PROVIDER, pk=12), approved))
        import wallet.media_access as module
        with as_console(module, {'report:view'}):
            self.assertTrue(read_provider_report(account(AccountType.STAFF), approved))
        with as_console(module, set()):
            self.assertFalse(read_provider_report(account(AccountType.STAFF), approved))

    def test_report_image_reads_its_report(self):
        from wallet.media_access import read_provider_report_image
        image = stub('wallet.providerreportimage',
                     report=SimpleNamespace(provider_account_id=7, status='DRAFT'))
        self.assertTrue(read_provider_report_image(account(), image))

    def test_console_only_documents_require_their_own_permission(self):
        import wallet.media_access as module
        from wallet.media_access import read_cash_deposit_topup, read_recharge_record
        topup = stub('wallet.cashdeposittopup')
        record = stub('wallet.rechargerecord')
        with as_console(module, {'recharge:view'}):
            self.assertTrue(read_recharge_record(account(AccountType.STAFF), record))
            self.assertFalse(read_cash_deposit_topup(account(AccountType.STAFF), topup))
        with as_console(module, {'escort:deposit_topup'}):
            self.assertTrue(read_cash_deposit_topup(account(AccountType.STAFF), topup))
        self.assertFalse(read_recharge_record(account(AccountType.PROVIDER), record))


class UsersReaderTest(SimpleTestCase):
    def test_voice_recording_is_owner_only_without_application_proof(self):
        from users.media_access import read_voice_recording
        recording = stub('users.voicerecording', owner_id=7)
        self.assertTrue(read_voice_recording(account(), recording))
        self.assertFalse(read_voice_recording(account(pk=12), recording))
        self.assertFalse(read_voice_recording(account(AccountType.BOSS), recording))
        self.assertFalse(read_voice_recording(account(AccountType.BOSS, can_view=False), recording))

    def test_escort_profile_and_registration(self):
        import users.media_access as module
        from users.media_access import read_escort_profile, read_provider_registration
        profile = stub('users.escortprofile', account_id=7)
        self.assertTrue(read_escort_profile(account(), profile))
        self.assertFalse(read_escort_profile(account(pk=12), profile))
        registration = stub('users.providerregistration')
        with as_console(module, {'registration:view'}):
            self.assertTrue(read_provider_registration(account(AccountType.STAFF), registration))
        with as_console(module, {'escort:view'}):
            self.assertFalse(read_provider_registration(account(AccountType.STAFF), registration))
            self.assertTrue(read_escort_profile(account(AccountType.STAFF), profile))


class ChatReaderTest(SimpleTestCase):
    def test_chat_image_follows_session_reader(self):
        from chat.media_access import read_chat_message_image
        message = stub('chat.chatmessage', session='session')
        with patch('chat.authorization.can_read_session', return_value=True):
            self.assertTrue(read_chat_message_image(account(AccountType.BOSS), message))
        with patch('chat.authorization.can_read_session', return_value=False):
            self.assertFalse(read_chat_message_image(account(AccountType.BOSS), message))