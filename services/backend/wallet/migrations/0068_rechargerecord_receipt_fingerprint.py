from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0067_closure_return_paid_terminal')]

    operations = [
        migrations.AddField(
            model_name='rechargerecord',
            name='receipt_fingerprint',
            field=models.CharField(blank=True, editable=False, max_length=64, null=True),
        ),
    ]
