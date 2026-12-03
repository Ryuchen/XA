from django.db import migrations, models


def restore_pending(apps, schema_editor):
    product = apps.get_model('wallet', 'PrepaidCardProduct')
    product.objects.using(schema_editor.connection.alias).filter(review='EXEMPT').update(
        review='PENDING', enabled=False,
    )


class Migration(migrations.Migration):
    dependencies = [('wallet', '0099_store_receipt_claim')]

    operations = [
        migrations.AlterField(
            model_name='prepaidcardproduct',
            name='review',
            field=models.CharField(
                choices=[('PENDING', '待审核'), ('APPROVED', '已通过'), ('REJECTED', '未通过'), ('EXEMPT', '免审')],
                default='PENDING', max_length=8,
            ),
        ),
        migrations.AddConstraint(
            model_name='prepaidcardproduct',
            constraint=models.CheckConstraint(
                condition=models.Q(review__in=['PENDING', 'APPROVED', 'REJECTED', 'EXEMPT'])
                & (models.Q(enabled=False) | models.Q(review__in=['APPROVED', 'EXEMPT'])),
                name='store_card_tier_review_allowed',
            ),
        ),
        migrations.RemoveConstraint(
            model_name='prepaidcardproduct',
            name='store_card_product_review_valid',
        ),
        migrations.RunPython(migrations.RunPython.noop, restore_pending),
    ]
