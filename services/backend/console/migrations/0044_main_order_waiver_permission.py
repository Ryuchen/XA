from django.db import migrations, models


def grant_waiver_permission(apps, schema_editor):
    roles = apps.get_model('console', 'AdminRole').objects.using(schema_editor.connection.alias)
    roles.get_or_create(code='aftersale', defaults={
        'name': '售后', 'description': '处理本店订单售后', 'sort_order': 4,
        'permissions': ['order:view', 'aftersale:waive_order'],
    })
    for role in roles.filter(
        models.Q(code__in=['super_admin', 'aftersale']) | models.Q(code__startswith='bootstrap_'),
    ):
        permissions = set(role.permissions or [])
        if role.code in ('super_admin', 'aftersale') or {'role:edit', 'admin:edit', 'audit:view'} <= permissions:
            role.permissions = sorted(permissions | {'aftersale:waive_order'})
            role.save(using=schema_editor.connection.alias, update_fields=['permissions'])


class Migration(migrations.Migration):
    dependencies = [('console', '0043_scrub_content_compliance_actor_labels')]
    operations = [migrations.RunPython(grant_waiver_permission, migrations.RunPython.noop)]
