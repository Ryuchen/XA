from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('users', '0065_precise_funding_refund_release')]

    operations = [
        migrations.AddField(
            model_name='providerpassrefund',
            name='funded_tail_hundredths',
            field=models.PositiveSmallIntegerField(default=0, editable=False),
        ),
        migrations.RemoveConstraint(model_name='providerpassrefund', name='pass_refund_amount_conserved'),
        migrations.RemoveConstraint(model_name='providerpassrefund', name='pass_refund_shop_tx_matches_fund'),
        migrations.AddConstraint(
            model_name='providerpassrefund',
            constraint=models.CheckConstraint(
                condition=(models.Q(funded_tail_hundredths=0, amount=models.F('funded_amount') + models.F('shortfall_amount'))
                           | models.Q(funded_tail_hundredths__range=(1, 9),
                                      amount=models.F('funded_amount') + models.F('shortfall_amount') + 1)),
                name='pass_refund_amount_conserved',
            ),
        ),
        migrations.AddConstraint(
            model_name='providerpassrefund',
            constraint=models.CheckConstraint(
                condition=(models.Q(funded_amount=0, funded_tail_hundredths=0, shop_transaction__isnull=True)
                           | (models.Q(funded_amount__gt=0) | models.Q(funded_tail_hundredths__gt=0))
                           & models.Q(shop_transaction__isnull=False)),
                name='pass_refund_shop_tx_matches_fund',
            ),
        ),
    ]
