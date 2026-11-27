from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('users', '0061_deposit_paid_hundredths')]

    operations = [
        migrations.AddField(model_name='escortprofile', name='total_reward_tail_hundredths',
                            field=models.PositiveSmallIntegerField(default=0, editable=False)),
        migrations.AddField(model_name='escortprofile', name='total_penalty_tail_hundredths',
                            field=models.PositiveSmallIntegerField(default=0, editable=False)),
        migrations.AddConstraint(
            model_name='escortprofile',
            constraint=models.CheckConstraint(
                condition=models.Q(total_reward_tail_hundredths__range=(0, 9), total_penalty_tail_hundredths__range=(0, 9)),
                name='escort_dispose_tails_valid',
            ),
        ),
    ]
