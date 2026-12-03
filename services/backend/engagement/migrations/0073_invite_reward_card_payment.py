import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def preserve_card_reward_evidence(apps, schema_editor):
    alias = schema_editor.connection.alias
    if (apps.get_model('engagement', 'InviteRewardReceipt').objects.using(alias)
            .filter(card_payment__isnull=False).exists()
            or apps.get_model('engagement', 'InviteRewardRuleVersion').objects.using(alias)
            .filter(request__response__has_key='last_store_card_order_payment_id').exists()):
        raise IrreversibleError('邀请积分已有原卡付款或卡扣规则凭证，请保留记录并前向修复')


class Migration(migrations.Migration):
    dependencies = [
        ('engagement', '0072_invite_reward'),
        ('wallet', '0105_store_card_order_payment'),
    ]

    operations = [
        migrations.AlterField(
            model_name='inviterewardreceipt',
            name='payment',
            field=models.OneToOneField(
                null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='wallet.transaction',
            ),
        ),
        migrations.AddField(
            model_name='inviterewardreceipt',
            name='card_payment',
            field=models.OneToOneField(
                null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='wallet.storecardorderpayment',
            ),
        ),
        migrations.AddConstraint(
            model_name='inviterewardreceipt',
            constraint=models.CheckConstraint(
                condition=(models.Q(payment__isnull=False, card_payment__isnull=True)
                           | models.Q(payment__isnull=True, card_payment__isnull=False)),
                name='invite_reward_one_original_payment',
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, preserve_card_reward_evidence),
    ]
