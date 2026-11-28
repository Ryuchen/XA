from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0321_addon_refund_earning_precision')]

    operations = [
        migrations.AddField(
            model_name='platformservicefeeaccrual',
            name='recorded_at',
            field=models.DateTimeField(null=True),
        ),
    ]
