from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0338_native_points_refund_share_precision")]

    operations = [
        migrations.AlterField(model_name="pointsnegotiationpostingshare", name=field, field=definition)
        for field, definition in (
            ("wallet_available_before", models.PositiveBigIntegerField(default=0)),
            ("deposit_paid_before", models.PositiveBigIntegerField(default=0)),
            ("wallet_deduction", models.PositiveBigIntegerField()),
            ("deposit_deduction", models.PositiveBigIntegerField()),
        )
    ]
