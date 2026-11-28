from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0083_wallet_book_write_gate')]

    operations = [
        migrations.CreateModel(
            name='WalletBookPause',
            fields=[
                ('request_id', models.CharField(max_length=64, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('conversion_result', models.JSONField(null=True)),
                ('resumed_at', models.DateTimeField(null=True)),
                ('resumed_coin_units', models.PositiveSmallIntegerField(choices=[(10, '十分位'), (100, '百分位')], null=True)),
            ],
        ),
    ]
