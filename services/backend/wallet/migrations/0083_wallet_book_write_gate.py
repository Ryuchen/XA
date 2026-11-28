from django.db import migrations, models


def initialize_gate(apps, schema_editor):
    apps.get_model('wallet', 'WalletBookWriteGate').objects.using(
        schema_editor.connection.alias).get_or_create(pk=1)


class Migration(migrations.Migration):
    dependencies = [('wallet', '0082_native_refund_deposit_precision')]

    operations = [
        migrations.CreateModel(
            name='WalletBookWriteGate',
            fields=[
                ('id', models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False, serialize=False)),
                ('paused', models.BooleanField(default=False)),
                ('pause_request_id', models.CharField(max_length=64, blank=True, default='')),
            ],
            options={'constraints': [
                models.CheckConstraint(condition=models.Q(id=1), name='wallet_book_write_gate_singleton'),
                models.CheckConstraint(condition=models.Q(paused=False) | ~models.Q(pause_request_id=''),
                                       name='wallet_book_pause_requires_request'),
            ]},
        ),
        migrations.RunPython(initialize_gate, migrations.RunPython.noop,
                             hints={'model_name': 'walletbookwritegate'}),
    ]
