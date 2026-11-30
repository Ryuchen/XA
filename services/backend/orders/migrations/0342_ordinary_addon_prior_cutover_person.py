from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0341_addon_handover_request_coin_units')]

    operations = [
        migrations.AddField(
            model_name='orderordinaryrefundaddonsettlementevidence',
            name='pre_cutover_person',
            field=models.ForeignKey('orders.OrderPointsSettlementPerson', on_delete=models.PROTECT,
                                    related_name='+', null=True, blank=True, editable=False),
        ),
        migrations.AddConstraint(
            model_name='orderordinaryrefundaddonsettlementevidence',
            constraint=models.CheckConstraint(
                condition=models.Q(pre_cutover_person__isnull=True) | models.Q(wallet_cutover__isnull=False),
                name='ordinary_addon_prior_requires_cutover'),
        ),
    ]
