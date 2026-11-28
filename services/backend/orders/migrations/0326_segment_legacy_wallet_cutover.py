from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0325_addon_refund_cash_consent')]

    operations = [
        migrations.AddField(model_name='ordersegmentsettlementmanifest', name='legacy_wallet_cutover',
                            field=models.JSONField(blank=True, null=True)),
    ]
