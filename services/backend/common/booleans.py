"""开关字面量：哪几种写法算「真」、哪几种算「假」，全后端只在这里定义。

这个模块不依赖 Django/DRF，配置加载期（`config/settings.py`）也能安全引用；
需要「传错了就报错」的调用方用 `common/params.py`，需要抛配置错误的地方自己判
`parse_token()` 的 None。
"""
#: 认作「真」的写法（统一小写比较）。新增只在这里加，不要在各处另判。
TRUE_TOKENS = frozenset({'1', 'true', 'yes', 'on'})

#: 认作「假」的写法。
FALSE_TOKENS = frozenset({'0', 'false', 'no', 'off'})


def parse_token(value):
    """把开关写法解析成 True/False；认不出的返回 None（交给调用方决定怎么办）。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return value != 0
    token = str(value).strip().lower()
    if token in TRUE_TOKENS:
        return True
    if token in FALSE_TOKENS:
        return False
    return None