from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0336_precise_funded_addon_shop_income')]

    operations = [
        migrations.AddField(
            model_name='platformservicefeeaccrual',
            name='settlement_license_reference',
            field=models.CharField(blank=True, default='', max_length=36),
            preserve_default=False,
        ),
    ]
