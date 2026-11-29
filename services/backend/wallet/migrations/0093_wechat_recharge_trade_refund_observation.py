from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0092_wechat_recharge_refund_request')]

    operations = [
        migrations.AddField(
            model_name='wechatrechargeintent',
            name='refund_observation',
            field=models.TextField(blank=True, default=''),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name='wechatrechargeintent',
            name='refund_transaction_id',
            field=models.CharField(blank=True, max_length=32, null=True, unique=True),
        ),
    ]
