from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('users', '0060_recruitment_admission')]

    operations = [
        migrations.AddField(
            model_name='escortprofile',
            name='deposit_paid_tail_hundredths',
            field=models.PositiveSmallIntegerField(default=0, editable=False),
        ),
        migrations.AddConstraint(
            model_name='escortprofile',
            constraint=models.CheckConstraint(
                condition=models.Q(deposit_paid_tail_hundredths__range=(0, 9)),
                name='escort_deposit_paid_tail_valid',
            ),
        ),
    ]
