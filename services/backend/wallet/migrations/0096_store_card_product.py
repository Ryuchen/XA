from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0095_wechat_recharge_close_evidence')]

    operations = [
        migrations.CreateModel(
            name='PrepaidCardProduct',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=80)),
                ('version', models.PositiveIntegerField(default=1)),
                ('opening_fen', models.PositiveBigIntegerField()),
                ('minimum_renewal_fen', models.PositiveBigIntegerField()),
                ('principal_ceiling_fen', models.PositiveBigIntegerField()),
                ('price_rate', models.PositiveSmallIntegerField()),
                ('eligible_service_ids', models.JSONField(blank=True, default=list)),
                ('enabled', models.BooleanField(default=False)),
                ('review', models.CharField(
                    choices=[('PENDING', '待审核'), ('APPROVED', '已通过'), ('REJECTED', '未通过')],
                    default='PENDING', max_length=8,
                )),
            ],
            options={'constraints': [
                models.CheckConstraint(
                    condition=models.Q(version__gt=0, opening_fen__gt=0, minimum_renewal_fen__gt=0,
                                       opening_fen__lte=models.F('principal_ceiling_fen'),
                                       minimum_renewal_fen__lte=models.F('principal_ceiling_fen'),
                                       principal_ceiling_fen__lte=2147483647, price_rate__lte=100),
                    name='store_card_product_terms_valid',
                ),
                models.CheckConstraint(
                    condition=models.Q(review__in=['PENDING', 'APPROVED', 'REJECTED'])
                    & (models.Q(enabled=False) | models.Q(review='APPROVED')),
                    name='store_card_product_review_valid',
                ),
            ]},
        ),
    ]
