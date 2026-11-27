"""Check the actual Docker MySQL connections and store registry without writes."""
import django

django.setup()

from django.db import connections
from stores.models import Store

expected = {
    'shenglang': ('tenant_shenglang', 'xa_test_docker_shenglang', 'sl.xa.localhost'),
    'xinan': ('tenant_xinan', 'xa_test_docker_xinan', 'xa.xa.localhost'),
}
servers = set()
for alias, name in [('default', 'xa_test_docker_control'),
                    *((alias, name) for alias, name, _ in expected.values())]:
    with connections[alias].cursor() as cursor:
        cursor.execute('SELECT DATABASE(), @@server_uuid')
        actual, server = cursor.fetchone()
    if actual != name or server in servers:
        raise RuntimeError(f'Database or instance mismatch: {alias}')
    print(f'{alias}: {actual}')
    servers.add(server)

for slug, (alias, _, host) in expected.items():
    store = Store.objects.get(slug=slug, database_alias=alias, initialized_at__isnull=False)
    if (store.boss_url != f'http://{host}:18080/boss/'
            or store.provider_url != f'http://{host}:18080/player/'):
        raise RuntimeError(f'Host mismatch: {slug}')
    print(f'{slug}: {store.status}, {host}')
