from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0339_native_points_external_recovery_precision'), ('wallet', '0084_wallet_book_pause')]

    operations = [
        migrations.AddField(
            model_name='orderordinaryrefundaddonsettlementevidence',
            name='wallet_cutover',
            field=models.ForeignKey('wallet.WalletBookPause', on_delete=models.PROTECT,
                                    related_name='+', null=True, blank=True, editable=False),
        ),
    ]
