from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('orders', '0323_precise_zero_completion_refund')]

    operations = [
        migrations.AddField(
            model_name='platformservicefeeaccrual',
            name='cancellation_refund',
            field=models.OneToOneField(null=True, on_delete=django.db.models.deletion.PROTECT,
                                       related_name='+', to='orders.orderrefund'),
        ),
        migrations.AddConstraint(
            model_name='platformservicefeeaccrual',
            constraint=models.CheckConstraint(condition=(models.Q(cancellation_refund__isnull=True)
                | models.Q(addon_settlement__isnull=True, status__in=['NOT_DUE', 'REVIEW'])),
                name='platform_fee_cancellation_shape'),
        ),
    ]
