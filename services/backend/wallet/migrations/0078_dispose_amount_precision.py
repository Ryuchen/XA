from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0077_cash_deposit_balance_tail')]

    operations = [
        migrations.AlterField(model_name='disposerecord', name='amount', field=models.PositiveBigIntegerField()),
        migrations.AddField(
            model_name='disposerecord',
            name='coin_units_per_coin',
            field=models.PositiveSmallIntegerField(choices=[(10, '十分位'), (100, '百分位')], default=10),
        ),
        migrations.AddConstraint(
            model_name='disposerecord',
            constraint=models.CheckConstraint(
                condition=models.Q(coin_units_per_coin=10) | models.Q(coin_units_per_coin=100, transaction__isnull=False),
                name='dispose_coin_unit_valid',
            ),
        ),
    ]
