from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('engagement', '0062_reward_claim_balance_transaction')]

    operations = [
        migrations.AlterField(model_name='orderfundingallocation', name='amount', field=models.PositiveBigIntegerField()),
        migrations.AlterField(model_name='orderfundingallocation', name='refunded_amount',
                              field=models.PositiveBigIntegerField(default=0)),
    ]
