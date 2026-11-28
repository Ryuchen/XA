from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('orders', '0315_addon_precise_pending_plan'),
    ]

    operations = [
        migrations.AddField(
            model_name='platformservicefeeaccrual',
            name='addon_settlement',
            field=models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                       related_name='platform_service_fee', to='orders.orderaddonsettlement'),
        ),
    ]
