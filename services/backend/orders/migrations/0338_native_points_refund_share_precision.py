from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0337_platform_fee_settlement_license")]

    operations = [
        migrations.AlterField(model_name="pointsnegotiationpostingshare", name=field,
                              field=models.PositiveBigIntegerField())
        for field in ("original_income", "burden", "pending_deduction", "retained_income")
    ]
