from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0340_ordinary_addon_settlement_wallet_cutover')]

    operations = [
        migrations.AddField(
            model_name='orderaddonhandover',
            name='request_coin_units_per_coin',
            field=models.PositiveSmallIntegerField(null=True, blank=True, editable=False,
                                                  choices=[(10, '十分位'), (100, '百分位')]),
        ),
        migrations.AddConstraint(
            model_name='orderaddonhandover',
            constraint=models.CheckConstraint(condition=models.Q(request_coin_units_per_coin__isnull=True)
                | models.Q(request_coin_units_per_coin__in=(10, 100)), name='addon_handover_request_coin_unit'),
        ),
    ]
