# Isolated migration draft. Assign the actual name and dependency at integration.

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('stores', '0051_h5_customization_project')]

    operations = [
        migrations.CreateModel(
            name='StoreH5PurchaseApplication',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('client_request_id', models.CharField(max_length=64)),
                ('actor_account_no', models.CharField(max_length=32)),
                ('expected_version', models.CharField(max_length=10)),
                ('note', models.TextField(max_length=2000)),
                ('outcome', models.CharField(max_length=8, choices=[('APPLIED', '已登记'), ('REJECTED', '未登记')])),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('store', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='+', to='stores.store')),
            ],
            options={'constraints': [
                models.UniqueConstraint(fields=('store', 'client_request_id'), name='h5_purchase_request_uniq'),
                models.CheckConstraint(condition=models.Q(outcome__in=['APPLIED', 'REJECTED']), name='h5_purchase_outcome_valid'),
            ]},
        ),
    ]
