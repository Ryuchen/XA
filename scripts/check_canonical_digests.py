#!/usr/bin/env python3
"""规范摘要守卫：禁止再手写 sha256(json.dumps(...)) 求凭证指纹。

为什么要有这条守卫：同一个语义（「把结构化成规范 JSON 后取摘要」）在本仓库
曾分散在 100 多个文件里，各自手写 json.dumps 的关键字。看似无害，实际有两类
真实风险：

1. 关键字漏写会静默改变字节。少一个 sort_keys、多写一个空格分隔符，摘要就
   换了值，而它已经被写进凭证行，历史记录再也核对不上。
2. 换个文件重写一遍，就多一套「标准」。改口径时要满仓库找。

现在这套语义只在 common/canonical_json.py 里实现一次，每种历史写法的字节
输出由 common/test_canonical_json.py 逐条钉死。本脚本负责拦住回退。

用法：
  python3 scripts/check_canonical_digests.py           检查（CI 用），发现问题退出码 1
  python3 scripts/check_canonical_digests.py --report  只列出当前手写点，不判失败

口径：
- 只查 services/backend 下的非迁移代码。
- 测试文件不查：测试里出现字面量 sha256(json.dumps(...)) 是有意的参照实现，
  它就该独立于被测代码，才能发现口径漂移。
- common/canonical_json.py 自身不查：它就是唯一实现。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / 'services' / 'backend'

SKIP_DIRS = {'migrations', '__pycache__', '.venv', 'node_modules', 'staticfiles', 'media'}
ALLOWED = {BACKEND / 'common' / 'canonical_json.py'}

# hashlib.sha256(json.dumps(...)) / sha256(json.dumps(...)) / md5(...) / sha1(...)
PATTERN = re.compile(
    r'(?:hashlib\.)?(?:sha(?:1|224|256|384|512)|md5)\s*\('
    r'\s*(?:\(\s*)*json\.dumps\s*\(',
    re.S,
)


def is_test_file(path: Path) -> bool:
    if path.name == 'conftest.py':
        return True
    if path.name.startswith('test_') or path.name.endswith('_test.py'):
        return True
    return 'tests' in path.parts


def scan() -> list[tuple[Path, int, str]]:
    hits: list[tuple[Path, int, str]] = []
    for path in sorted(BACKEND.rglob('*.py')):
        if SKIP_DIRS & set(path.parts):
            continue
        if path in ALLOWED or is_test_file(path):
            continue
        text = path.read_text(encoding='utf-8', errors='replace')
        if 'json.dumps' not in text:
            continue
        for match in PATTERN.finditer(text):
            line = text.count('\n', 0, match.start()) + 1
            snippet = text.splitlines()[line - 1].strip()
            hits.append((path.relative_to(BACKEND.parent.parent), line, snippet[:110]))
    return hits


def main() -> int:
    hits = scan()
    report_only = '--report' in sys.argv[1:]

    if not hits:
        print('规范摘要守卫：未发现手写 sha256(json.dumps(...))。')
        return 0

    print('规范摘要守卫：以下位置仍在手写结构化摘要，请改用 common.canonical_json.digest()。')
    for path, line, snippet in hits:
        print(f'  {path}:{line}  {snippet}')

    if report_only:
        print(f'\n共 {len(hits)} 处（仅报告，不判失败）。')
        return 0

    print(f'\n共 {len(hits)} 处。语义等价对照见 services/backend/common/test_canonical_json.py。')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())