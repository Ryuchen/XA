from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0094_wechat_recharge_external_refund')]

    operations = [
        migrations.AddField(model_name='wechatrechargeintent', name='channel_close_evidence',
                            field=models.TextField(blank=True)),
    ]
