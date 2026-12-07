#!/usr/bin/env python3
"""平台后台准入守卫：不许再手写「本域超管 + 某权限」的判定。

平台后台有一批只有独立授权的平台超管能用的接口。判定条件本来一模一样：

    is_admin_host(request.get_host()) and platform_may(request.platform_account, 'stores:manage')

却在 6 个文件里各写了一遍。判定口径一旦要加一条（比如再校验在线授权快照），
就得记住改 6 处，漏一处就是某个入口还能被旧口径进。现在唯一实现是
`services/backend/stores/platform_gate.py`。

用法：
  python3 scripts/check_platform_gate.py           检查（CI 用），退出码 1 表示有回退
  python3 scripts/check_platform_gate.py --report  只列出当前手写点，不判失败
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STORES = ROOT / 'services' / 'backend' / 'stores'
ALLOWED = {STORES / 'platform_gate.py'}

NEEDLES = (
    'is_admin_host(request.get_host()) and platform_may(',
    'is_admin_host(request.get_host()) or not platform_may(',
)


def main() -> int:
    report = '--report' in sys.argv
    hits = []
    for path in sorted(STORES.glob('*.py')):
        if path in ALLOWED or path.name.startswith('test_'):
            continue
        text = path.read_text()
        for number, line in enumerate(text.split('\n'), 1):
            if any(needle in line for needle in NEEDLES):
                hits.append(f'services/backend/stores/{path.name}:{number}')

    if not hits:
        print('平台准入守卫：没有发现手写判定。')
        return 0

    print(f'平台准入守卫：发现 {len(hits)} 处手写判定')
    for hit in hits:
        print(f'  {hit}')
    print('改法：视图类混入 PlatformAdminGateMixin（要别的权限就设 gate_action），')
    print('函数里用 stores.platform_gate.can_access(request, action)。')
    return 0 if report else 1


if __name__ == '__main__':
    raise SystemExit(main())