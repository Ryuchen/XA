from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from config.asgi import application
from orders.tests.factories import make_console_user
from site_messages.notifier import notify_messages_after_commit
from stores.context import resolve_store, store_context


@override_settings(ALLOWED_HOSTS=['sl.esports.club', 'admin.esports.club'], LEGACY_FORCE_AUTH_COMPAT=False,
                   STORE_CHANNEL_LAYER={'BACKEND': 'channels.layers.InMemoryChannelLayer'},
                   CHANNEL_LAYERS={'default': {'BACKEND': 'stores.channels.StoreChannelLayer'}})
class BossReentryMessageSocketTests(TransactionTestCase):
    def test_existing_socket_closes_and_new_socket_skips_notifications_from_old_cycle(self):
        store = resolve_store()
        with store_context(store):
            account = ClubAccount.objects.create_account(username='socket-reentry-boss', account_type='BOSS')
            old_cycle = account.business_cycle
            old_access = issue_account_tokens(account)[0]
            user = make_console_user(['user:view', 'user:retire'])
            operator = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = operator
            user.admin_membership.save(update_fields=['account'])
            admin = APIClient(HTTP_HOST='admin.esports.club',
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(operator)[0])

        def retire_and_reenter():
            endpoint = f'/api/admin/users/{account.pk}/'
            preview = admin.get(endpoint + 'retire-preview/').data['data']
            self.assertTrue(preview['can_retire'], preview)
            result = admin.post(endpoint + 'retire/', {'confirm': True, 'reason': '隔离测试旧连接',
                                'confirmation_token': preview['confirmation_token']}, format='json')
            self.assertEqual(result.status_code, 200, result.data)
            with store_context(store):
                account.refresh_from_db()
                return issue_account_tokens(account)[0], account.business_cycle

        def notify(cycle):
            with store_context(store):
                notify_messages_after_commit(account.pk, business_cycle=cycle)

        def socket(token):
            return WebsocketCommunicator(application, f'/ws/orders/?token={token}', headers=[(b'host', b'sl.esports.club')])

        async def verify():
            before = socket(old_access)
            self.assertTrue((await before.connect())[0])
            event = {'type': 'site_message_update', 'data': {}}
            try:
                await database_sync_to_async(notify)(old_cycle)
                self.assertEqual(await before.receive_json_from(), event)
                fresh_access, fresh_cycle = await database_sync_to_async(retire_and_reenter)()
                self.assertEqual(fresh_cycle, old_cycle + 1)
                await database_sync_to_async(notify)(fresh_cycle)
                self.assertEqual(await before.receive_output(), {'type': 'websocket.close', 'code': 4401})
            finally:
                await before.disconnect()

            after = socket(fresh_access)
            self.assertTrue((await after.connect())[0])
            try:
                await database_sync_to_async(notify)(old_cycle)
                self.assertTrue(await after.receive_nothing(timeout=0.15))
                await database_sync_to_async(notify)(fresh_cycle)
                self.assertEqual(await after.receive_json_from(), event)
            finally:
                await after.disconnect()

        async_to_sync(verify)()
