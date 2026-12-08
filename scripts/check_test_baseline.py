#!/usr/bin/env python3
"""全量用例守卫：只拦「新增失败」，不要求存量失败清零。

为什么要有这条守卫：`config.test_settings` 的全量套件里有一批用例依赖本机没有的
门店配置（`门店会员规则尚未配置`）、真实渠道凭据和计时器，在干净环境里本来就是红的
（基线 7388 个用例里 778 失败 + 331 错误）。只要拿「退出码为 0」当门禁，CI 永远是红
的，等于没有门禁；而不管失败名单，又会让新改动悄悄多弄坏几条用例。

做法：把某一版的失败名单冻结成 baseline。每次跑完比对：
- 出现 baseline 之外的新失败 → 退出码 1，并打印用例名，照着修；
- 存量失败修好了 → 只打印数量，提示用 `--write-baseline` 收紧（基线只许变小）。

用法：
  python3 scripts/check_test_baseline.py --log /tmp/suite.log           比对（CI 用）
  python3 scripts/check_test_baseline.py --log /tmp/suite.log --write-baseline
口径见 docs/development/topics/architecture/decisions/0012-known-failing-tests-baseline.md
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

BASELINE = Path(__file__).resolve().parent / 'known-failing-tests.txt'

# django 的 unittest 输出：`FAIL: test_x (module.Class.test_x)` / `ERROR: test_y (...)`
HEADER = re.compile(r'^(?:FAIL|ERROR): (\S+) \(([^)]+)\)', re.MULTILINE)


def parse_failures(log_path: Path) -> set[str]:
    text = log_path.read_text(errors='replace')
    found = set()
    for _name, dotted in HEADER.findall(text):
        # dotted 形如 orders.tests.test_x.Class.method
        found.add(dotted.strip())
    return found


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--log', required=True, type=Path, help='测试输出日志')
    parser.add_argument('--write-baseline', action='store_true', help='把当前失败名单写进基线')
    args = parser.parse_args()

    if not args.log.exists():
        print(f'找不到日志：{args.log}')
        return 2
    current = parse_failures(args.log)
    if not current:
        print(f'{args.log.name} 里没有解析到任何失败；如果套件确实全绿，这就是好消息。')

    if args.write_baseline:
        BASELINE.write_text('\n'.join(sorted(current)) + '\n' if current else '')
        print(f'已写入基线：{len(current)} 条已知失败')
        return 0

    baseline = set(BASELINE.read_text().split()) if BASELINE.exists() else set()
    new = sorted(current - baseline)
    fixed = sorted(baseline - current)
    if fixed:
        print(f'有 {len(fixed)} 条存量失败已修复，可用 --write-baseline 收紧基线：')
        for name in fixed[:5]:
            print(f'  + {name}')
    if not new:
        print(f'用例守卫：没有新增失败（已知失败 {len(current)} 条，基线 {len(baseline)} 条）。')
        return 0
    print(f'用例守卫：新增 {len(new)} 条失败')
    for name in new[:40]:
        print(f'  ! {name}')
    if len(new) > 40:
        print(f'  ……另有 {len(new) - 40} 条')
    return 1


if __name__ == '__main__':
    sys.exit(main())