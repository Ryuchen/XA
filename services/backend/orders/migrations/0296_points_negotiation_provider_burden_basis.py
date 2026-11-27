from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0295_staff_auditions')]

    operations = [
        migrations.AddField(
            model_name='pointsnegotiationterms',
            name='provider_burden_basis',
            field=models.CharField(blank=True, editable=False, max_length=16, null=True),
        ),
    ]
