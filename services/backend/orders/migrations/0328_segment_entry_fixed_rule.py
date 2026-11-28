from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0327_native_wallet_service_transfer')]

    operations = [
        migrations.AddField(model_name='ordersegmentfinancialsnapshot', name='entry_fixed_rule',
                            field=models.JSONField(blank=True, null=True)),
    ]
