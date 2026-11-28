from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0079_commissioned_precise_refunds')]

    operations = [
        migrations.AlterField(
            model_name='refunddepositincomeapplication',
            name='available_amount',
            field=models.PositiveBigIntegerField(),
        ),
        migrations.AlterField(
            model_name='refunddepositincomeapplication',
            name='applied_amount',
            field=models.PositiveBigIntegerField(default=0),
        ),
    ]
