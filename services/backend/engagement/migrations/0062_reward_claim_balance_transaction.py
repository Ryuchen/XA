import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('engagement', '0061_default_payment_source_units'),
        ('wallet', '0078_dispose_amount_precision'),
    ]

    operations = [
        migrations.AddField(
            model_name='rewardclaim',
            name='balance_transaction',
            field=models.OneToOneField(blank=True, editable=False, null=True, related_name='balance_reward_claim',
                on_delete=django.db.models.deletion.PROTECT, to='wallet.transaction'),
        ),
    ]
