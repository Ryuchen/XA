import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('club_accounts', '0012_licensequota_active_count'),
        ('engagement', '0058_h5page_h5pageversion_h5page_current_version_and_more'),
    ]

    operations = [
        migrations.CreateModel(
            name='StoreFollow',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('business_cycle', models.PositiveIntegerField()),
                ('followed_at', models.DateTimeField()),
                ('unfollowed_at', models.DateTimeField(blank=True, null=True)),
                ('account', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                              to='club_accounts.clubaccount')),
            ],
            options={
                'constraints': [
                    models.UniqueConstraint(fields=('account', 'business_cycle'), name='store_follow_account_cycle'),
                    models.CheckConstraint(condition=models.Q(business_cycle__gt=0),
                                           name='store_follow_cycle_positive'),
                ],
                'indexes': [
                    models.Index(fields=['unfollowed_at', '-followed_at', '-id'], name='store_follow_active_order'),
                ],
            },
        ),
    ]
