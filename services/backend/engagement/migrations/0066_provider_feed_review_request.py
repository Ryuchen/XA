import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('club_accounts', '0012_licensequota_active_count'),
        ('engagement', '0065_provider_feed_draft'),
    ]

    operations = [
        migrations.AddField(
            model_name='providerfeeddraft',
            name='version',
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddConstraint(
            model_name='providerfeeddraft',
            constraint=models.CheckConstraint(condition=models.Q(version__gt=0),
                                              name='provider_feed_draft_version_positive'),
        ),
        migrations.CreateModel(
            name='ProviderFeedReviewRequest',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('draft_version', models.PositiveIntegerField()),
                ('submitted_text', models.TextField(max_length=2000)),
                ('client_request_id', models.CharField(max_length=64)),
                ('submitted_at', models.DateTimeField(auto_now_add=True)),
                ('author', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                              related_name='+', to='club_accounts.clubaccount')),
                ('draft', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                             related_name='+', to='engagement.providerfeeddraft')),
            ],
            options={
                'constraints': [
                    models.UniqueConstraint(fields=('author', 'client_request_id'),
                                            name='provider_feed_review_request_key'),
                    models.CheckConstraint(condition=models.Q(draft_version__gt=0),
                                           name='provider_feed_review_version_positive'),
                ],
            },
        ),
    ]
