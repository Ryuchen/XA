from unittest import skipIf

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from .migration_isolation import IsolatedMigrationDatabaseMixin


@skipIf(bool(settings.MIGRATION_MODULES), 'Requires real migrations')
class StaffAuditionQuoteMigrationTest(IsolatedMigrationDatabaseMixin, TransactionTestCase):
    def test_original_confirmed_amount_and_digest_keep_their_unit(self):
        old = [('orders', '0328_segment_entry_fixed_rule')]
        target = [('orders', '0329_staff_audition_quote_unit')]
        executor = MigrationExecutor(connection)
        executor.migrate(old)
        apps = executor.loader.project_state(old).apps
        accounts = apps.get_model('club_accounts', 'ClubAccount').objects
        boss = accounts.create(username='quote-boss', account_type='BOSS', account_no='quote-boss')
        lead = accounts.create(username='quote-lead', account_type='PROVIDER', account_no='quote-lead')
        session = apps.get_model('chat', 'ChatSession').objects.create(account_id=boss.pk)
        service = apps.get_model('orders', 'ServiceItem').objects.create(name='原试音服务', price=9990)
        group = apps.get_model('orders', 'StaffAuditionGroup').objects.create(name='试音组')
        now = timezone.now()
        audition = apps.get_model('orders', 'StaffAudition').objects.create(session_id=session.pk, boss_id=boss.pk,
            boss_cycle=1, service_id=service.pk, terms={}, details={}, client_request_id='audition-original',
            group_id=group.pk, active_group_id=group.pk, status='CONFIRMED', created_at=now, expires_at=now)
        voice = apps.get_model('users', 'VoiceRecording').objects.create(owner_id=lead.pk, audio='fixture.wav',
            title='试音', content_type='audio/wav', duration_ms=5000, size=500)
        candidate = apps.get_model('orders', 'StaffAuditionCandidate').objects.create(audition_id=audition.pk,
            lead_id=lead.pk, lead_cycle=1, lead_recording_id=voice.pk, created_at=now)
        quote = {'options': {'payment_method': 'WALLET'}, 'quote': {'amount': 9990}}
        confirmation = apps.get_model('orders', 'StaffAuditionConfirmation').objects.create(audition_id=audition.pk,
            candidate_id=candidate.pk, client_request_id='quote-original', token_digest='a' * 64,
            quote=quote, confirmed_at=now)

        executor = MigrationExecutor(connection)
        executor.migrate(target)
        model = executor.loader.project_state(target).apps.get_model('orders', 'StaffAuditionConfirmation')
        saved = model.objects.get(pk=confirmation.pk)
        self.assertEqual((saved.quote_coin_units_per_coin, saved.quote, saved.token_digest, saved.confirmed_at),
                         (10, quote, 'a' * 64, now))
        with self.assertRaises(IntegrityError), transaction.atomic():
            model.objects.filter(pk=saved.pk).update(quote_coin_units_per_coin=1)
