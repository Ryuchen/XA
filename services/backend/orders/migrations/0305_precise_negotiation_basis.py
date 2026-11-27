from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0304_precise_addon_settlement')]

    operations = [migrations.AddField(
        model_name='negotiationproposal', name='precise_basis', field=models.JSONField(editable=False, null=True),
    )]
