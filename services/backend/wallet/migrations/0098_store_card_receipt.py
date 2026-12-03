import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0097_boss_card')]

    operations = [
        migrations.CreateModel(
            name='StoreCardReceipt',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('kind', models.CharField(choices=[('OPENING', '开卡'), ('RENEWAL', '续充')], max_length=8)),
                ('paid_fen', models.PositiveBigIntegerField()),
                ('trade_no', models.CharField(max_length=64)),
                ('receipt_key', models.CharField(editable=False, max_length=64, unique=True)),
                ('recorded_at', models.DateTimeField(auto_now_add=True)),
                ('card', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                           related_name='receipts', to='wallet.bosscard')),
                ('operator', models.ForeignKey(limit_choices_to={'account_type': 'STAFF'},
                                               on_delete=django.db.models.deletion.PROTECT,
                                               related_name='+', to='club_accounts.clubaccount')),
            ],
            options={'constraints': [
                models.CheckConstraint(
                    condition=models.Q(paid_fen__gt=0, paid_fen__lte=2147483647, kind__in=['OPENING', 'RENEWAL'])
                    & ~models.Q(trade_no='') & ~models.Q(receipt_key=''),
                    name='store_card_receipt_terms_valid',
                ),
            ]},
        ),
    ]
