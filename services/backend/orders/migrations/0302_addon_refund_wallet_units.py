from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0301_widen_refund_recovery_amount')]

    operations = [
        migrations.AddField(
            model_name='orderaddonrefund', name='buyer_coin_units_per_coin',
            field=models.PositiveSmallIntegerField(choices=[(10, '十分位'), (100, '百分位')], default=10),
        ),
        migrations.AddConstraint(
            model_name='orderaddonrefund',
            constraint=models.CheckConstraint(condition=models.Q(buyer_coin_units_per_coin__in=(10, 100)),
                                              name='addon_refund_buyer_coin_units_valid'),
        ),
    ]
