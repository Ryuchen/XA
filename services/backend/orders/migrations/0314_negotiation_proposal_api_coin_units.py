from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('orders', '0313_native_refund_deposit_precision')]

    operations = [
        migrations.AddField(
            model_name='negotiationproposal',
            name='api_coin_units_per_coin',
            field=models.PositiveSmallIntegerField(editable=False, null=True),
        ),
        migrations.AddConstraint(
            model_name='negotiationproposal',
            constraint=models.CheckConstraint(
                condition=models.Q(api_coin_units_per_coin__isnull=True)
                | models.Q(api_coin_units_per_coin=100, precise_basis__isnull=True),
                name='neg_proposal_api_coin_units',
            ),
        ),
    ]
