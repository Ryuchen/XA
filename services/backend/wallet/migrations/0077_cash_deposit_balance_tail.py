from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0076_deposit_refund_application_precision')]

    operations = [
        migrations.AddField(
            model_name='cashdeposittopup',
            name='paid_tail_hundredths',
            field=models.PositiveSmallIntegerField(default=0, editable=False),
        ),
        migrations.AddConstraint(
            model_name='cashdeposittopup',
            constraint=models.CheckConstraint(condition=models.Q(paid_tail_hundredths__lt=10),
                                              name='cash_deposit_tail_lt_fen'),
        ),
    ]
