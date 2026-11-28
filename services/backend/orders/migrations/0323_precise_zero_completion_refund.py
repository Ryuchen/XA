from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('orders', '0322_platform_fee_recording_time')]

    operations = [
        migrations.AddField(
            model_name='orderprecisesettlement',
            name='zero_completion_refund',
            field=models.OneToOneField(editable=False, null=True, on_delete=django.db.models.deletion.PROTECT,
                                       related_name='+', to='orders.orderrefund'),
        ),
        migrations.AddField(
            model_name='orderprecisesettlementshare',
            name='zero_completion_refund',
            field=models.OneToOneField(editable=False, null=True, on_delete=django.db.models.deletion.PROTECT,
                                       related_name='+', to='orders.orderrefund'),
        ),
        migrations.RemoveConstraint(model_name='orderprecisesettlementshare', name='precise_settlement_share_posting'),
        migrations.RemoveConstraint(model_name='orderprecisesettlement', name='precise_settlement_shop_posting'),
        migrations.AddConstraint(
            model_name='orderprecisesettlementshare',
            constraint=models.CheckConstraint(condition=models.Q(posted_at__isnull=True, income_transaction__isnull=True,
                                                                 zero_completion_refund__isnull=True)
                | models.Q(posted_at__isnull=False, provider_income=0, income_transaction__isnull=True)
                | models.Q(posted_at__isnull=False, income_transaction__isnull=True, zero_completion_refund__isnull=False)
                | models.Q(posted_at__isnull=False, provider_income__gt=0, income_transaction__isnull=False,
                           zero_completion_refund__isnull=True), name='precise_settlement_share_posting'),
        ),
        migrations.AddConstraint(
            model_name='orderprecisesettlement',
            constraint=models.CheckConstraint(condition=(models.Q(zero_completion_refund__isnull=True) & ((
                models.Q(finalized_hourly_shop_income__isnull=True) & (
                models.Q(finalized_at__isnull=True, shop_transaction__isnull=True, finalized_handoff__isnull=True)
                | models.Q(finalized_at__isnull=False, finalized_handoff__isnull=False)
                | models.Q(finalized_at__isnull=False, finalized_handoff__isnull=True, shop_income=0, shop_transaction__isnull=True)
                | models.Q(finalized_at__isnull=False, finalized_handoff__isnull=True, shop_income__gt=0, shop_transaction__isnull=False)))
                | (models.Q(finalized_hourly_shop_income__isnull=False, finalized_at__isnull=False, finalized_handoff__isnull=True,
                            finalized_hourly_shop_income__lte=models.F('shop_income')) & (
                    models.Q(finalized_hourly_shop_income=0, shop_transaction__isnull=True)
                    | models.Q(finalized_hourly_shop_income__gt=0, shop_transaction__isnull=False)))))
                | models.Q(zero_completion_refund__isnull=False, finalized_at__isnull=False,
                           finalized_hourly_shop_income__isnull=True, finalized_handoff__isnull=True, shop_transaction__isnull=True),
                name='precise_settlement_shop_posting'),
        ),
    ]
