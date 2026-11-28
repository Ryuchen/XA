from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0084_wallet_book_pause')]

    operations = [
        migrations.AlterField(model_name='settlementclockevidence', name='operation', field=models.CharField(
            max_length=16, choices=[('SUBMIT', '报单提交'), ('REVIEW', '报单审核'), ('PLAN', '结算计划'),
                ('PERSON', '逐人结算'), ('CUTOVER', '钱包入账单位切换'), ('ADDON', '加购逐段结算'),
                ('FINALIZE', '整单结算'), ('FREEZE', '收益冻结'), ('RELEASE', '收益解冻')])),
    ]
