import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0093_wechat_recharge_trade_refund_observation')]

    operations = [
        migrations.CreateModel(
            name='WeChatRechargeExternalRefund',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('merchant_refund_no', models.CharField(max_length=64, unique=True)),
                ('channel_refund_id', models.CharField(max_length=32, unique=True)),
                ('amount_fen', models.PositiveIntegerField()),
                ('refunded_at', models.DateTimeField()),
                ('finance_account_id', models.UUIDField()),
                ('evidence_signature', models.TextField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('receipt', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='external_refunds',
                                              to='wallet.wechatrechargereceipt')),
            ],
            options={'constraints': [models.CheckConstraint(condition=models.Q(amount_fen__gt=0),
                                                            name='wechat_external_refund_positive')]},
        ),
    ]
