from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('orders', '0319_platform_service_fee_main_zero'),
    ]

    operations = [
        migrations.AddField(
            model_name='orderprecisesettlement',
            name='vip_discount_terms',
            field=models.JSONField(editable=False, null=True),
        ),
    ]
