from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from celery.contrib.testing.worker import start_worker
from django.conf import settings
from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone

from common.mysql_test_support import mysql_settlement_time, require_disposable_mysql
from orders.tests.factories import make_provider, make_wallet
from stores.context import current_store
from stores.db import transaction
from stores.test_certificate_admission_mysql import _store_task_app
from wallet.income import hold_provider_income
from wallet.models import SettlementClockEvidence, Transaction
from wallet.settlement_clocks import current_rules, sample
from wallet.tasks import release_due_provider_income


@skipUnless(
    settings.SETTINGS_MODULE in {'config.container_test_settings', 'config.mysql_test_settings'},
    'Requires the registered single-store MySQL test database',
)
class IncomeReleaseWorkerMySQLTest(TransactionTestCase):
    def test_early_wakeups_wait_for_the_store_clock(self):
        require_disposable_mysql(connection)
        store = current_store()
        provider = make_provider(deposit_mode='CASH')
        wallet = make_wallet(provider, balance=480)
        freeze_hours = current_rules()['income_freeze_hours']
        self.assertGreater(freeze_hours, 0)
        with transaction.atomic():
            fixture_clock = sample(fresh=True)
            income = Transaction.objects.create(
                wallet=wallet, tx_type=Transaction.TxType.INCOME, amount=360,
                balance_before=120, balance_after=480, remark='隔离提前唤醒收益',
            )
            hold = hold_provider_income(
                income, profile=provider.escort_profile, hold_hours=freeze_hours, deposit_percent=0, now=fixture_clock,
            )
        deadline = hold.release_at
        self.assertEqual(deadline, fixture_clock.at + timedelta(hours=freeze_hours))
        releases = wallet.transactions.filter(tx_type=Transaction.TxType.EARNINGS_RELEASE)
        receipts = SettlementClockEvidence.objects.filter(subject_type='HOLD', subject_id=hold.pk, operation='RELEASE')
        early = deadline - timedelta(microseconds=1)
        app_at = deadline + timedelta(seconds=1)
        database_at = early
        observations = []

        with _store_task_app(registered_redis=False) as (app, queue):
            task = app.tasks[release_due_provider_income.name]
            original_run = task.run

            def run_at_store_time():
                self.assertEqual(current_store().slug, store.slug)
                try:
                    # The worker opens its own MySQL session after the task header binds the store.
                    with mysql_settlement_time(database_at), patch('django.utils.timezone.now', return_value=app_at):
                        clock = sample(fresh=True)
                        connection_id = clock.evidence['connection_id']
                        self.assertEqual(clock.at, database_at)
                        self.assertNotEqual(connection_id, fixture_clock.evidence['connection_id'])
                        released = original_run()
                        observations.append((task.request.id, clock.at, timezone.now(), connection_id, released))
                        return released
                finally:
                    connections.close_all()

            def wake():
                result = task.apply_async(headers={'store_slug': store.slug})
                released = result.get(timeout=15, disable_sync_subtasks=False)
                self.assertEqual(observations[-1][0], result.id)
                return released

            with (patch.object(task, 'run', run_at_store_time),
                  start_worker(app, pool='solo', queues=[queue], perform_ping_check=False)):
                for _ in range(2):
                    self.assertEqual(wake(), 0)
                    hold.refresh_from_db()
                    wallet.refresh_from_db()
                    self.assertEqual((hold.released_at, hold.release_transaction_id), (None, None))
                    self.assertEqual((wallet.balance, wallet.frozen_amount), (120, 360))
                    self.assertFalse(releases.exists())
                    self.assertFalse(receipts.exists())

                database_at = deadline
                self.assertEqual(wake(), 1)

        self.assertEqual([(db_at, host_at, count) for _, db_at, host_at, _, count in observations],
                         [(early, app_at, 0), (early, app_at, 0), (deadline, app_at, 1)])
        self.assertEqual(len({task_id for task_id, *_ in observations}), 3)
        hold.refresh_from_db()
        wallet.refresh_from_db()
        release = releases.get()
        receipt = receipts.get()
        self.assertEqual((wallet.balance, wallet.frozen_amount), (480, 0))
        self.assertEqual((hold.released_at, hold.release_transaction_id), (deadline, release.pk))
        self.assertEqual((release.amount, release.balance_before, release.balance_after), (360, 120, 480))
        self.assertEqual((receipt.observed_at, receipt.deadline_at), (deadline, deadline))
        self.assertEqual(receipt.clock_evidence['connection_id'], observations[-1][3])
        wakes = [(task_id, db_at.isoformat(), host_at.isoformat(), cid, count)
                 for task_id, db_at, host_at, cid, count in observations]
        print(f'early income wake store={store.slug} db={connection.settings_dict["NAME"]} '
              f'wallet={wallet.pk} hold={hold.pk} freeze_hours={freeze_hours} '
              f'deadline={deadline.isoformat()} release={release.pk}/{release.amount} '
              f'units={release.coin_units_per_coin} receipt={receipt.pk} wakes={wakes}', flush=True)
