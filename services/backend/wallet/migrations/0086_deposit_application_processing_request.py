from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('wallet', '0085_settlement_wallet_cutover_clock')]

    operations = [
        migrations.AddField(
            model_name='depositrefundapplication',
            name='processing_request',
            field=models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                       related_name='+', to='wallet.idempotencykey'),
        ),
    ]
