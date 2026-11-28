from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0314_negotiation_proposal_api_coin_units'),
    ]

    operations = [
        migrations.AddField(
            model_name='orderaddonrefundproposal',
            name='precise_pending_plan',
            field=models.JSONField(blank=True, null=True),
        ),
    ]
