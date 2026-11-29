from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def preserve_original_terms(apps, schema_editor):
    plan = apps.get_model('orders', 'OrderPreciseSettlement')
    if plan.objects.using(schema_editor.connection.alias).filter(discount_terms__isnull=False).exists():
        raise IrreversibleError('已有百分位优惠订单原分账凭证，请保留该字段')


class Migration(migrations.Migration):
    dependencies = [('orders', '0330_precise_addon_zero_share')]
    operations = [
        migrations.AddField(model_name='orderprecisesettlement', name='discount_terms',
                            field=models.JSONField(editable=False, null=True)),
        migrations.RunPython(migrations.RunPython.noop, preserve_original_terms),
    ]
