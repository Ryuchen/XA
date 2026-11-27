import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('users', '0061_deposit_paid_hundredths'),
        ('wallet', '0074_precise_settlement_clock_subjects'),
    ]

    operations = [
        migrations.CreateModel(
            name='PreciseEarningsDeposit',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('account_business_cycle', models.PositiveIntegerField()),
                ('income_percent', models.PositiveSmallIntegerField()),
                ('deposit_required', models.PositiveBigIntegerField()),
                ('paid_before', models.PositiveBigIntegerField()),
                ('paid_after', models.PositiveBigIntegerField()),
                ('income_transaction', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,
                    related_name='precise_earnings_deposit', to='wallet.transaction')),
                ('profile', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                    related_name='precise_earnings_deposits', to='users.escortprofile')),
                ('provider_transaction', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,
                    related_name='+', to='wallet.transaction')),
                ('store_transaction', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,
                    related_name='+', to='wallet.transaction')),
            ],
            options={
                'constraints': [models.CheckConstraint(
                    condition=models.Q(account_business_cycle__gt=0, income_percent__range=(1, 100),
                                       paid_after__gt=models.F('paid_before'), paid_after__lte=models.F('deposit_required')),
                    name='precise_earnings_deposit_amounts_valid',
                )],
            },
        ),
    ]
