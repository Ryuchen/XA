"""全量用例守卫：只拦「新增失败」，不要求存量失败清零。

只接受完整的 Django 测试结果。CI 传入实际退出码，区分已知失败与执行中断。
用 --write-baseline 收紧已修复的条目，不允许写入新失败。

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


RESULT = re.compile(
    r'^Ran (\d+) tests? in [\d.]+s\n\n(OK|FAILED)(?: \(([^)]+)\))?$',
    re.MULTILINE,
)


def parse_failures(log_path: Path, exit_code: int | None = None) -> set[str]:
    text = log_path.read_text(errors='replace')
    summaries = list(RESULT.finditer(text))
    if len(summaries) != 1:
        raise ValueError('缺少完整的 Django 测试结果，或日志包含多次运行')
    summary = summaries[0]
    if 'Traceback (most recent call last):' in text[summary.end():]:
        raise ValueError('测试汇总后仍有未处理的异常')
    ran, status, details = summary.groups()
    discovered = re.findall(r'^Found (\d+) test\(s\)\.', text, re.MULTILINE)
    if not int(ran) or discovered != [ran]:
        raise ValueError(f'测试数量异常，发现 {discovered}，运行 {ran}')
    counts = {}
    if details:
        for item in details.split(', '):
            key, count = item.split('=')
            counts[key] = int(count)
    if counts.get('unexpected successes') or counts.get('skipped', 0) == int(ran):
        raise ValueError('存在意外成功或全部用例被跳过')
    headers = HEADER.findall(text)
    # 子测试会多次报告同一方法。先核对报告条数，再按用例名去重。
    if (len(headers) != counts.get('failures', 0) + counts.get('errors', 0)
            or bool(headers) != (status == 'FAILED')):
        raise ValueError('失败明细和汇总不一致')
    if exit_code is not None and exit_code != int(status == 'FAILED'):
        raise ValueError(f'测试进程退出码 {exit_code} 与 {status} 不符')
    return {dotted.strip() for _, dotted in headers}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--log', required=True, type=Path, help='测试输出日志')
    parser.add_argument('--exit-code', type=int, help='Django 测试进程退出码')
    parser.add_argument('--write-baseline', action='store_true', help='把当前失败名单写进基线')
    args = parser.parse_args()

    try:
        current = parse_failures(args.log, args.exit_code)
        baseline = set(BASELINE.read_text().split())
    except (OSError, ValueError) as error:
        print(f'用例守卫无法判定结果：{error}', file=sys.stderr)
        return 2

    new = sorted(current - baseline)
    fixed = sorted(baseline - current)
    if args.write_baseline and not new:
        BASELINE.write_text(''.join(f'{name}\n' for name in sorted(current)))
        print(f'已写入基线：{len(current)} 条已知失败')
        return 0
    if fixed:
        print(f'有 {len(fixed)} 条存量失败本次未出现，确认全量回归后可收紧基线：')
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
