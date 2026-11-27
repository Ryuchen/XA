from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0075_precise_earnings_deposit')]

    operations = [
        migrations.AddField(
            model_name='depositrefundapplication',
            name='coin_units_per_coin',
            field=models.PositiveSmallIntegerField(choices=[(10, '十分位'), (100, '百分位')], default=10),
        ),
        migrations.AddConstraint(
            model_name='depositrefundapplication',
            constraint=models.CheckConstraint(condition=models.Q(coin_units_per_coin__in=[10, 100]),
                                              name='deposit_application_coin_unit_valid'),
        ),
    ]
