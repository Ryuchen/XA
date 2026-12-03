import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def preserve_invite_reward_evidence(apps, schema_editor):
    alias = schema_editor.connection.alias
    for name in ('InviteRewardRuleVersion', 'InviteRewardReceipt'):
        if apps.get_model('engagement', name).objects.using(alias).exists():
            raise IrreversibleError('邀请积分已有规则版本或发放原证，请保留记录并前向修复')


class Migration(migrations.Migration):
    dependencies = [
        ('engagement', '0071_provider_feed_gift'),
        ('wallet', '0104_store_card_bank_entry'),
    ]

    operations = [
        migrations.CreateModel(
            name='InviteRewardRuleVersion',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('effective_at', models.DateTimeField(db_index=True)),
                ('minimum_net_coin_hundredths', models.PositiveBigIntegerField()),
                ('reward_point_hundredths', models.PositiveBigIntegerField()),
                ('request', models.OneToOneField(
                    on_delete=django.db.models.deletion.PROTECT, related_name='+', to='wallet.idempotencykey',
                )),
            ],
            options={'constraints': [
                models.CheckConstraint(
                    condition=models.Q(reward_point_hundredths__gt=0), name='invite_rule_positive_reward',
                ),
            ]},
        ),
        migrations.CreateModel(
            name='InviteRewardReceipt',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('buyer_business_cycle', models.PositiveIntegerField()),
                ('inviter_business_cycle', models.PositiveIntegerField()),
                ('paid_coin_hundredths', models.PositiveBigIntegerField()),
                ('refunded_coin_hundredths', models.PositiveBigIntegerField()),
                ('refund_ids', models.JSONField(default=list)),
                ('earlier_payments', models.JSONField(default=list)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('invitation', models.OneToOneField(
                    on_delete=django.db.models.deletion.PROTECT, related_name='invite_reward', to='wallet.idempotencykey',
                )),
                ('request', models.OneToOneField(
                    on_delete=django.db.models.deletion.PROTECT, related_name='+', to='wallet.idempotencykey',
                )),
                ('rule', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='engagement.inviterewardruleversion')),
                ('payment', models.OneToOneField(
                    on_delete=django.db.models.deletion.PROTECT, related_name='+', to='wallet.transaction',
                )),
                ('ledger', models.OneToOneField(
                    on_delete=django.db.models.deletion.PROTECT, related_name='+', to='engagement.pointledger',
                )),
            ],
            options={'constraints': [
                models.CheckConstraint(
                    condition=models.Q(paid_coin_hundredths__gt=0,
                                       refunded_coin_hundredths__lte=models.F('paid_coin_hundredths')),
                    name='invite_reward_original_amounts',
                ),
            ]},
        ),
        migrations.RunPython(migrations.RunPython.noop, preserve_invite_reward_evidence),
    ]
