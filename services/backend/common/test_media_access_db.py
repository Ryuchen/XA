"""私有媒体判定里需要真库的分支。

桩测试（`common/test_media_access.py`）覆盖不到 `LegacyAccountMap` 这类查库分支，
这里用最小真实记录补齐；SA05 试听仍以 `users.test_voice_multistore` 的集成用例为准
（它用真实 `EscortProfile`，桩测试在结构上抓不到属性归属错误）。
"""
from django.test import TestCase

from club_accounts.models import ClubAccount, LegacyAccountMap
from common.private_media import may_read
from wallet.models import ProviderReport


def provider_account(username, cycle=3):
    from django.contrib.auth import get_user_model
    user = get_user_model().objects.create_user(
        username=username, password='x', role=get_user_model().Role.PROVIDER,
    )
    account = ClubAccount.objects.create_account(
        username=username, account_type=ClubAccount.AccountType.PROVIDER, business_cycle=cycle,
    )
    return user, account


class LegacyReportOwnerTest(TestCase):
    def test_legacy_mapping_lets_the_mapped_account_see_its_own_report(self):
        user, account = provider_account('legacy-report-owner')
        LegacyAccountMap.objects.create(legacy_user_id=user.pk, account=account, legacy_role=user.role)
        report = ProviderReport.objects.create(
            provider=user, provider_account=None, game_name='王者荣耀', amount=100,
            status=ProviderReport.Status.DRAFT,
        )
        self.assertTrue(may_read(account, report))

    def test_other_provider_still_denied_and_drafts_stay_private(self):
        owner_user, _owner = provider_account('legacy-report-other-owner')
        _other_user, other = provider_account('legacy-report-outsider')
        report = ProviderReport.objects.create(
            provider=owner_user, provider_account=None, game_name='王者荣耀', amount=100,
            status=ProviderReport.Status.DRAFT,
        )
        self.assertFalse(may_read(other, report))