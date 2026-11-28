from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('orders', '0320_precise_settlement_vip_discount'),
    ]

    operations = [
        migrations.AlterField(
            model_name='orderaddonrefundearningdeduction',
            name='amount',
            field=models.PositiveBigIntegerField(),
        ),
        migrations.AddField(
            model_name='orderaddonrefundearningdeduction',
            name='coin_units_per_coin',
            field=models.PositiveSmallIntegerField(choices=[(10, '十分位'), (100, '百分位')], default=10),
        ),
        migrations.AddConstraint(
            model_name='orderaddonrefundearningdeduction',
            constraint=models.CheckConstraint(condition=models.Q(coin_units_per_coin__in=(10, 100)),
                                              name='addon_refund_earning_coin_unit_valid'),
        ),
    ]
