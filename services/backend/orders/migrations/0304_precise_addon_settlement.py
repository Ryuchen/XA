import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0303_addon_intent_confirmation_units')]

    operations = [
        migrations.AlterField(model_name='orderaddonfundingallocation', name='amount',
                              field=models.PositiveBigIntegerField()),
        migrations.AlterField(model_name='orderaddonfundingallocation', name='refunded_amount',
                              field=models.PositiveBigIntegerField(default=0)),
        migrations.AddField(
            model_name='orderaddonsettlement', name='precise_settlement',
            field=models.ForeignKey(blank=True, null=True, related_name='addon_settlements',
                on_delete=django.db.models.deletion.PROTECT, to='orders.orderprecisesettlement'),
        ),
        migrations.AddField(
            model_name='orderaddonsettlement', name='shop_income_transaction',
            field=models.OneToOneField(blank=True, null=True, related_name='+',
                on_delete=django.db.models.deletion.PROTECT, to='wallet.transaction'),
        ),
        migrations.RemoveConstraint(model_name='orderaddonsettlement', name='addon_settlement_one_parent'),
        migrations.AddConstraint(model_name='orderaddonsettlement', constraint=models.CheckConstraint(condition=(
            models.Q(order_settlement__isnull=False, refund_settlement__isnull=True, precise_settlement__isnull=True) |
            models.Q(order_settlement__isnull=True, refund_settlement__isnull=False, precise_settlement__isnull=True) |
            models.Q(order_settlement__isnull=True, refund_settlement__isnull=True, precise_settlement__isnull=False)
        ), name='addon_settlement_one_parent')),
        migrations.AddConstraint(model_name='orderaddonsettlement', constraint=models.CheckConstraint(
            condition=models.Q(shop_income_transaction__isnull=True) | models.Q(precise_settlement__isnull=False),
            name='addon_separate_shop_income_precise',
        )),
    ]
