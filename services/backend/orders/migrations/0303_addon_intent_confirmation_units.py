from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0302_addon_refund_wallet_units')]

    operations = [
        migrations.AddField(
            model_name='orderaddonintent',
            name='confirmation_coin_units_per_coin',
            field=models.PositiveSmallIntegerField(choices=[(10, '十分位'), (100, '百分位')], editable=False, null=True),
        ),
        migrations.AddConstraint(
            model_name='orderaddonintent', constraint=models.CheckConstraint(
                condition=models.Q(confirmation_coin_units_per_coin__isnull=True)
                    | models.Q(confirmation_coin_units_per_coin__in=(10, 100)),
                name='addon_intent_confirmation_units_valid'),
        ),
    ]
