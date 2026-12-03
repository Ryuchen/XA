import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def preserve_paid_publication_links(apps, schema_editor):
    links = apps.get_model('engagement', 'ProviderFeedGift')
    if links.objects.using(schema_editor.connection.alias).exists():
        raise IrreversibleError('已有动态赠礼原发布关联，请保留礼物单和来源并前向修复')


class Migration(migrations.Migration):

    dependencies = [
        ('engagement', '0070_provider_feed_evaluation_review'),
    ]

    operations = [
        migrations.CreateModel(
            name='ProviderFeedGift',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('order', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name='+', to='orders.order')),
                ('publication', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='+', to='engagement.providerfeedpublication')),
            ],
        ),
        migrations.RunPython(migrations.RunPython.noop, preserve_paid_publication_links),
    ]
