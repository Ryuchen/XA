from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0342_ordinary_addon_prior_cutover_person')]

    operations = [
        migrations.AddField(
            model_name='orderordinaryrefundaddonsettlementevidence',
            name='pre_cutover_deposits',
            field=models.JSONField(blank=True, editable=False, null=True),
        ),
        migrations.AddConstraint(
            model_name='orderordinaryrefundaddonsettlementevidence',
            constraint=models.CheckConstraint(
                condition=models.Q(pre_cutover_deposits__isnull=True) | models.Q(pre_cutover_person__isnull=False),
                name='ordinary_prior_deposits_require_person',
            ),
        ),
    ]
