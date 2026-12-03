from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless

from django.conf import settings
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.exceptions import NotFound, PermissionDenied

from club_accounts.license_quota import rejoin_if_retired
from club_accounts.models import ClubAccount
from console.models import AdminMembership
from engagement.retirement import preview_retirement, retire
from orders.tests.factories import make_console_user
from stores.context import store_context
from stores.models import Store
from .group_models import StoreUserGroup, StoreUserGroupChange, StoreUserGroupMember
from .store_user_groups import (
    GroupRequestConflict,
    add_group_member,
    create_group,
    is_current_group_member,
    list_current_group_members,
    remove_group_member,
)


# Exercise the registered permission engine without binding a public group policy.
PERMISSION = 'message:push'


def make_store(alias):
    return Store.objects.create(slug=alias.replace('_', '-') + '-user-group', name=alias,
                                database_alias=alias, status=Store.Status.ACTIVE)


def make_staff(account_id=7101, permissions=(PERMISSION, 'user:retire')):
    user = make_console_user(permissions)
    account = ClubAccount.objects.create_account(pk=account_id, username=f'group-staff-{account_id}',
                                                 account_type=ClubAccount.AccountType.STAFF)
    AdminMembership.objects.filter(user=user).update(account=account)
    return account


def make_member():
    return ClubAccount.objects.create_account(pk=7102, username='group-boss',
                                               account_type=ClubAccount.AccountType.BOSS)


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class StoreUserGroupTests(TestCase):
    databases = {'default', 'store_a', 'store_b'}

    @classmethod
    def setUpTestData(cls):
        cls.first = make_store('store_a')
        cls.second = make_store('store_b')

    def test_equal_group_and_account_numbers_resolve_only_in_the_current_store(self):
        groups, operators, accounts, memberships = [], [], [], []
        for store in (self.first, self.second):
            with store_context(store):
                group = StoreUserGroup.objects.create(pk=7103, name=store.slug)
                operator, account = make_staff(), make_member()
                receipt = add_group_member(operator, group, account, 'same-add', required_permission=PERMISSION)
                groups.append(group)
                operators.append(operator)
                accounts.append(account)
                memberships.append(receipt.member)

        with store_context(self.second):
            self.assertFalse(is_current_group_member(groups[0], accounts[1]))
            self.assertFalse(is_current_group_member(groups[1], accounts[0]))
            with self.assertRaises(PermissionDenied):
                list_current_group_members(operators[0], groups[1], required_permission=PERMISSION)
            with self.assertRaises(NotFound):
                list_current_group_members(operators[1], groups[0], required_permission=PERMISSION)
            with self.assertRaises(NotFound):
                add_group_member(operators[1], groups[1], accounts[0], 'foreign-account',
                                 required_permission=PERMISSION)
            with self.assertRaises(NotFound):
                remove_group_member(operators[1], groups[1], memberships[0], 'foreign-membership',
                                    required_permission=PERMISSION)
            roster = list_current_group_members(operators[1], groups[1], required_permission=PERMISSION)
            self.assertEqual(
                [(row._state.db, row.pk, row.group.name, row.account_id, row.business_cycle) for row in roster],
                [(self.second.database_alias, memberships[1].pk, self.second.slug,
                  accounts[1].pk, accounts[1].business_cycle)],
            )
            remove_group_member(operators[1], groups[1], roster[0], 'remove', required_permission=PERMISSION)
            self.assertFalse(is_current_group_member(groups[1], accounts[1]))
            self.assertEqual(StoreUserGroupChange.objects.count(), 2)

        with store_context(self.first):
            self.assertTrue(is_current_group_member(groups[0], accounts[0]))
            roster = list_current_group_members(operators[0], groups[0], required_permission=PERMISSION)
            self.assertEqual(
                [(row._state.db, row.pk, row.group.name, row.account_id, row.business_cycle) for row in roster],
                [(self.first.database_alias, memberships[0].pk, self.first.slug,
                  accounts[0].pk, accounts[0].business_cycle)],
            )
            self.assertEqual(StoreUserGroupChange.objects.count(), 1)

    def test_replays_restore_the_original_result_without_reopening_membership(self):
        with store_context(self.first):
            operator, account = make_staff(), make_member()
            created = create_group(operator, '测试群', 'create', required_permission=PERMISSION)
            group = created.group
            self.assertEqual(create_group(operator, '测试群', 'create', required_permission=PERMISSION).pk, created.pk)
            with self.assertRaises(GroupRequestConflict):
                create_group(operator, '不同的群', 'create', required_permission=PERMISSION)
            with self.assertRaises(GroupRequestConflict):
                add_group_member(operator, group, account, 'create', required_permission=PERMISSION)

            added = add_group_member(operator, group, account, 'add', required_permission=PERMISSION)
            repeated = add_group_member(operator, group, account, 'repeat-add', required_permission=PERMISSION)
            self.assertFalse(repeated.changed)
            self.assertEqual(repeated.member_id, added.member_id)
            removed = remove_group_member(operator, group, added.member, 'remove', required_permission=PERMISSION)
            self.assertTrue(removed.changed)
            self.assertFalse(is_current_group_member(group, account))
            self.assertEqual(add_group_member(operator, group, account, 'repeat-add',
                                              required_permission=PERMISSION).pk, repeated.pk)
            self.assertFalse(is_current_group_member(group, account))

            readmitted = add_group_member(operator, group, account, 'add-again', required_permission=PERMISSION)
            self.assertNotEqual(readmitted.member_id, added.member_id)
            self.assertEqual(remove_group_member(operator, group, added.member, 'remove',
                                                 required_permission=PERMISSION).pk, removed.pk)
            late_remove = remove_group_member(operator, group, added.member, 'late-remove',
                                              required_permission=PERMISSION)
            self.assertFalse(late_remove.changed)
            with self.assertRaises(GroupRequestConflict):
                remove_group_member(operator, group, readmitted.member, 'remove', required_permission=PERMISSION)
            self.assertEqual([row.pk for row in list_current_group_members(operator, group,
                             required_permission=PERMISSION)], [readmitted.member_id])
            self.assertEqual(StoreUserGroup.objects.count(), 1)
            self.assertEqual(StoreUserGroupMember.objects.count(), 2)
            self.assertEqual(StoreUserGroupChange.objects.count(), 6)

    def test_retirement_and_reentry_do_not_restore_the_former_membership(self):
        with store_context(self.first):
            operator, account = make_staff(), make_member()
            group = create_group(operator, '退店测试群', 'create', required_permission=PERMISSION).group
            member = add_group_member(operator, group, account, 'add', required_permission=PERMISSION).member
            self.assertEqual([row.pk for row in list_current_group_members(operator, group,
                             required_permission=PERMISSION)], [member.pk])
            preview = preview_retirement(account, operator)
            self.assertTrue(preview['can_retire'], preview)
            retired = retire(account, operator, '合成账号退店测试', preview['confirmation_token'])
            self.assertFalse(is_current_group_member(group, retired))
            self.assertFalse(is_current_group_member(group, account))
            self.assertEqual(list_current_group_members(operator, group, required_permission=PERMISSION), [])
            rejoined = rejoin_if_retired(retired)
            self.assertEqual(rejoined.pk, account.pk)
            self.assertTrue(rejoined.license_membership_active)
            self.assertGreater(rejoined.business_cycle, member.business_cycle)
            self.assertFalse(is_current_group_member(group, rejoined))
            self.assertEqual(list_current_group_members(operator, group, required_permission=PERMISSION), [])
            with self.assertRaises(GroupRequestConflict):
                add_group_member(operator, group, rejoined, 'add', required_permission=PERMISSION)
            with self.assertRaises(GroupRequestConflict):
                add_group_member(operator, group, account, 'stale-cycle', required_permission=PERMISSION)

            new_member = add_group_member(operator, group, rejoined, 'new-cycle', required_permission=PERMISSION).member
            self.assertTrue(is_current_group_member(group, rejoined))
            self.assertFalse(is_current_group_member(group, account))
            self.assertEqual([row.pk for row in list_current_group_members(operator, group,
                             required_permission=PERMISSION)], [new_member.pk])
            self.assertTrue(StoreUserGroupMember.objects.filter(pk=member.pk, removed_at__isnull=True).exists())

    def test_current_staff_permission_is_required_even_on_retry(self):
        with store_context(self.first):
            operator, account = make_staff(), make_member()
            view_only = make_staff(7104, ('chat:supervise', 'message:view'))
            for denied in (account, view_only):
                with self.assertRaises(PermissionDenied):
                    create_group(denied, '无权建群', 'denied', required_permission=PERMISSION)
            with self.assertRaises(PermissionDenied):
                create_group(operator, '未绑定权限', 'unbound', required_permission=None)
            created = create_group(operator, '撤权测试群', 'create', required_permission=PERMISSION)
            member = add_group_member(operator, created.group, account, 'add', required_permission=PERMISSION).member
            AdminMembership.objects.filter(pk=operator.admin_membership.pk).update(is_active=False)
            with self.assertRaises(PermissionDenied):
                create_group(operator, '撤权测试群', 'create', required_permission=PERMISSION)
            with self.assertRaises(PermissionDenied):
                list_current_group_members(operator, created.group, required_permission=PERMISSION)
            with self.assertRaises(PermissionDenied):
                remove_group_member(operator, created.group, member, 'remove', required_permission=PERMISSION)
            self.assertTrue(is_current_group_member(created.group, account))
            self.assertEqual(StoreUserGroupChange.objects.count(), 2)

        with store_context(None), self.assertRaises(PermissionDenied):
            create_group(operator, '没有本店上下文', 'no-store', required_permission=PERMISSION)


@skipUnless(connection.vendor == 'mysql' and 'store_a' in settings.DATABASES, 'requires tenant MySQL row locks')
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class StoreUserGroupMySQLTests(TransactionTestCase):
    databases = {'default', 'store_a'} if 'store_a' in settings.DATABASES else {'default'}

    def test_concurrent_retries_and_independent_adds_share_one_membership(self):
        store = make_store('store_a')
        with store_context(store):
            operator, account = make_staff(), make_member()
            another = make_staff(7104)
            group = create_group(operator, '并发测试群', 'create', required_permission=PERMISSION).group
        gate = Barrier(3)

        def add(staff):
            close_old_connections()
            try:
                with store_context(store):
                    gate.wait(timeout=10)
                    result = add_group_member(staff, group, account, 'same-request', required_permission=PERMISSION)
                    return result.pk, result.member_id
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=3) as pool:
            first, replay, independent = pool.map(add, [operator, operator, another])

        self.assertEqual(first, replay)
        self.assertNotEqual(first[0], independent[0])
        self.assertEqual(first[1], independent[1])
        with store_context(store):
            self.assertEqual(StoreUserGroupMember.objects.count(), 1)
            self.assertEqual(StoreUserGroupChange.objects.filter(changed=True, member_id=first[1]).count(), 1)
