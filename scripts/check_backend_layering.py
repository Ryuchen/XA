#!/usr/bin/env python3
"""后端模块依赖守卫：冻结现有跨 app 依赖，拦住新增。

为什么用基线而不是直接禁止：当前 20 个 app 之间几乎两两互相引用（顶层 import
6754 处、函数体内延迟 import 7915 处），一步改成单向依赖不可能完成。这里改为
「已经存在的依赖边只许减少，不许新增」，让后续每一轮治理的下降量可度量。

用法：
  python3 scripts/check_backend_layering.py           检查（CI 用），发现问题退出码 1
  python3 scripts/check_backend_layering.py --update  当前状态存为新基线
  python3 scripts/check_backend_layering.py --report  只打印当前依赖图，不比对

基线文件：scripts/backend-layering-baseline.json
口径：
- 只统计 app 之间的 import，app 内 import 不记。
- 测试文件（test_*.py、tests/、conftest.py、以及 *_test.py）不统计：
  测试引用多个 app 是正常的，计进去会淹没真实耦合。
- 顶层 import 与函数体内 import 分开计数：后者是绕开循环依赖的补救手段，
  大量存在说明依赖方向本身有问题，要单独看。
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / 'services' / 'backend'
BASELINE = Path(__file__).resolve().parent / 'backend-layering-baseline.json'

# 不参与依赖统计的目录：配置、脚本、静态资源、构建产物。
SKIP_DIRS = {'config', 'scripts', 'staticfiles', '__pycache__', '.venv', 'node_modules'}


def is_test_file(path: Path) -> bool:
    """测试文件不参与统计。"""
    if path.name in ('conftest.py',):
        return True
    if path.name.startswith('test_') or path.name.endswith('_test.py'):
        return True
    return 'tests' in path.parts


def apps() -> list[str]:
    return sorted(
        d.name for d in BACKEND.iterdir()
        if d.is_dir() and (d / '__init__.py').exists() and d.name not in SKIP_DIRS
    )


def collect(app_names: list[str]) -> tuple[Counter, Counter, dict]:
    """返回 (顶层依赖边计数, 延迟依赖边计数, 每文件明细)。"""
    pattern = re.compile(r'^(\s*)(?:from|import)\s+(' + '|'.join(app_names) + r')\b')
    top: Counter = Counter()
    lazy: Counter = Counter()
    files: dict[str, dict[str, int]] = {}

    for app in app_names:
        for path in (BACKEND / app).rglob('*.py'):
            if 'migrations' in path.parts or is_test_file(path):
                continue
            rel = str(path.relative_to(BACKEND))
            for line in path.read_text(errors='ignore').splitlines():
                match = pattern.match(line)
                if not match or match.group(2) == app:
                    continue
                key = f'{app}->{match.group(2)}'
                if match.group(1):
                    lazy[key] += 1
                    files.setdefault(key, Counter())[rel] += 1
                else:
                    top[key] += 1
                    files.setdefault(key, Counter())[rel] += 1
    return top, lazy, {k: dict(v) for k, v in files.items()}


def measure() -> dict:
    app_names = apps()
    top, lazy, files = collect(app_names)
    return {
        'apps': app_names,
        'top': dict(sorted(top.items())),
        'lazy': dict(sorted(lazy.items())),
        'files': {k: dict(sorted(v.items(), key=lambda kv: -kv[1])[:5]) for k, v in sorted(files.items())},
    }


def report(current: dict) -> None:
    print(f'app 数：{len(current["apps"])}')
    print(f'顶层跨 app import：{sum(current["top"].values())}')
    print(f'延迟跨 app import：{sum(current["lazy"].values())}')
    print()
    print(f'{"依赖边":28} {"顶层":>6} {"延迟":>6}')
    for key in sorted(set(current['top']) | set(current['lazy'])):
        print(f'{key:28} {current["top"].get(key, 0):6d} {current["lazy"].get(key, 0):6d}')


def check(current: dict) -> int:
    if not BASELINE.exists():
        print(f'缺少基线文件：{BASELINE}', file=sys.stderr)
        print('先运行 --update 生成。', file=sys.stderr)
        return 1
    baseline = json.loads(BASELINE.read_text())
    problems: list[str] = []

    for kind, label in (('top', '顶层'), ('lazy', '延迟')):
        base = baseline.get(kind, {})
        for key, count in current[kind].items():
            allowed = base.get(key, 0)
            if allowed == 0:
                samples = ', '.join(list(current['files'].get(key, {}))[:3])
                problems.append(f'新增依赖边（{label}）：{key} ×{count}    例：{samples}')
            elif count > allowed:
                problems.append(f'依赖边增长（{label}）：{key} {allowed} → {count}')

    if problems:
        print('后端分层守卫未通过：', file=sys.stderr)
        for item in problems:
            print(f'  {item}', file=sys.stderr)
        print(file=sys.stderr)
        print('说明：新增跨 app 依赖会破坏模块边界。如果确实需要，', file=sys.stderr)
        print('请先在 docs/development/topics/architecture/ 记录理由与依赖方向，', file=sys.stderr)
        print('再运行 --update 更新基线。', file=sys.stderr)
        return 1

    total_top = sum(current['top'].values())
    total_lazy = sum(current['lazy'].values())
    base_top = sum(baseline.get('top', {}).values())
    base_lazy = sum(baseline.get('lazy', {}).values())
    print(
        f'后端分层守卫通过：顶层 {total_top}（基线 {base_top}）、'
        f'延迟 {total_lazy}（基线 {base_lazy}），无新增依赖边。'
    )
    return 0


def main() -> int:
    current = measure()
    if '--report' in sys.argv:
        report(current)
        return 0
    if '--update' in sys.argv:
        BASELINE.write_text(json.dumps(current, ensure_ascii=False, indent=2) + '\n')
        print(f'已更新基线：{BASELINE}')
        print(f'顶层 {sum(current["top"].values())}，延迟 {sum(current["lazy"].values())}')
        return 0
    return check(current)


if __name__ == '__main__':
    raise SystemExit(main())