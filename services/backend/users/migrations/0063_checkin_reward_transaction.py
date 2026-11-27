import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('users', '0062_dispose_total_tails'), ('wallet', '0078_dispose_amount_precision')]

    operations = [
        migrations.AddField(
            model_name='checkinrecord',
            name='reward_transaction',
            field=models.OneToOneField(blank=True, editable=False, null=True, related_name='checkin_reward',
                on_delete=django.db.models.deletion.PROTECT, to='wallet.transaction'),
        ),
    ]
