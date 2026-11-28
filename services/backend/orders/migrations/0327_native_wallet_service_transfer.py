from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0326_segment_legacy_wallet_cutover')]

    operations = [
        migrations.AddField(model_name='orderoriginalsharetransfer', name='native_wallet_proof',
                            field=models.JSONField(blank=True, null=True)),
    ]
