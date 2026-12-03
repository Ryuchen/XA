import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('club_accounts', '0012_licensequota_active_count'),
        ('engagement', '0064_h5_brand_change'),
    ]

    operations = [
        migrations.CreateModel(
            name='ProviderFeedDraft',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('business_cycle', models.PositiveIntegerField()),
                ('text', models.TextField(max_length=2000)),
                ('client_request_id', models.CharField(max_length=64)),
                ('submitted_at', models.DateTimeField(auto_now_add=True)),
                ('withdrawn_at', models.DateTimeField(blank=True, null=True)),
                ('author', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                              related_name='+', to='club_accounts.clubaccount')),
            ],
            options={
                'constraints': [
                    models.UniqueConstraint(fields=('author', 'client_request_id'), name='provider_feed_draft_request'),
                    models.CheckConstraint(condition=models.Q(business_cycle__gt=0), name='provider_feed_draft_cycle'),
                ],
            },
        ),
    ]
