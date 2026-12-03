from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('wallet', '0098_store_card_receipt')]

    operations = [
        migrations.CreateModel(
            name='StoreReceiptClaim',
            fields=[
                ('receipt_key', models.CharField(editable=False, max_length=64, primary_key=True, serialize=False)),
                ('purpose', models.CharField(choices=[('WALLET', '普通钱包'), ('CARD', '店存卡')], max_length=6)),
            ],
            options={'constraints': [
                models.CheckConstraint(
                    condition=~models.Q(receipt_key='') & models.Q(purpose__in=['WALLET', 'CARD']),
                    name='store_receipt_claim_valid',
                ),
            ]},
        ),
    ]
