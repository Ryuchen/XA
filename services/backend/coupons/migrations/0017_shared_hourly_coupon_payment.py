import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('coupons', '0016_rate_coupon_no_nominal_amount'),
        ('wallet', '0001_initial'),
    ]

    operations = [
        migrations.CreateModel(
            name='SharedHourlyCouponPayment',
            fields=[
                ('payment', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, primary_key=True,
                                                 related_name='shared_hourly_coupon', serialize=False,
                                                 to='wallet.transaction')),
                ('coupon', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='+',
                                             to='coupons.usercoupon')),
                ('signed_terms', models.TextField(editable=False)),
            ],
        ),
    ]
