from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('stores', '0048_store_order_export_audit')]

    operations = [
        migrations.AddField(
            model_name='storeprovisioningclaim',
            name='wallet_coin_units_per_coin',
            field=models.PositiveSmallIntegerField(choices=[(10, '十分位'), (100, '百分位')], default=10, editable=False),
        ),
        migrations.AddConstraint(
            model_name='storeprovisioningclaim',
            constraint=models.CheckConstraint(condition=models.Q(wallet_coin_units_per_coin__in=(10, 100)),
                                              name='store_claim_wallet_coin_units_valid'),
        ),
    ]
