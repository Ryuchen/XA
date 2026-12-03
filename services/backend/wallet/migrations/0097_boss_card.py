import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('club_accounts', '0012_licensequota_active_count'),
        ('wallet', '0096_store_card_product'),
    ]

    operations = [
        migrations.CreateModel(
            name='BossCard',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('status', models.CharField(
                    choices=[('ACTIVE', '已激活'), ('FROZEN', '已冻结'), ('CLOSED', '已退卡')], max_length=8,
                )),
                ('principal_hundredths', models.PositiveBigIntegerField(default=0)),
                ('opening_version', models.PositiveIntegerField()),
                ('opening_price_rate', models.PositiveSmallIntegerField()),
                ('opening_service_ids', models.JSONField(blank=True, default=list)),
                ('boss', models.ForeignKey(
                    limit_choices_to={'account_type': 'BOSS'}, on_delete=django.db.models.deletion.PROTECT,
                    related_name='store_cards', to='club_accounts.clubaccount',
                )),
                ('product', models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, related_name='cards', to='wallet.prepaidcardproduct',
                )),
            ],
            options={'constraints': [
                models.CheckConstraint(
                    condition=models.Q(opening_version__gt=0, opening_price_rate__lte=100,
                                       principal_hundredths__lte=21_474_836_470,
                                       status__in=['ACTIVE', 'FROZEN', 'CLOSED']),
                    name='boss_card_terms_valid',
                ),
                models.CheckConstraint(
                    condition=~models.Q(status='CLOSED') | models.Q(principal_hundredths=0),
                    name='boss_card_closed_principal_zero',
                ),
            ]},
        ),
    ]
