from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0324_platform_fee_cancellation')]

    operations = [
        migrations.AddField(
            model_name='orderaddonrefunddecision',
            name='cash_terms_digest',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
    ]
