from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0328_segment_entry_fixed_rule')]

    operations = [
        migrations.AddField(model_name='staffauditionconfirmation', name='quote_coin_units_per_coin',
                            field=models.PositiveSmallIntegerField(default=10, editable=False)),
        migrations.AddConstraint(model_name='staffauditionconfirmation', constraint=models.CheckConstraint(
            condition=models.Q(quote_coin_units_per_coin__in=(10, 100)), name='staff_audition_quote_coin_unit_valid')),
    ]
