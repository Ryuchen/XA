"""查询串与请求体里的开关解析：全后端只在这里判断「这是个真值吗」。

为什么单独成模块：同一个开关，前端可能传 `1`、`'true'`、`'True'` 或真布尔。
迁移前视图里各写一套判断，接受的写法互不相同——有的认 `yes`，有的只认
`'true'/'True'`，前端换个大小写筛选结果就变，从外部看不出来是哪套在生效。

两档口径，按「传错了该不该报错」选：

- `truthy()`：宽松。认得的真值给 True，认得的假值给 False，认不出的给
  default。用于「不传就是关」的开关。
- `parse_flag()`：严格但不抛错，认不出的返回 None，由调用方用自己的错误外壳
  报字段错误——各接口的错误体形状是既有契约，不能在这里统一成一种。

字面量本体在 `common/booleans.py`（不依赖 DRF，配置加载期也能用）。
"""
from .booleans import parse_token


def truthy(value, default=False):
    """宽松判断。空值、认不出的写法都返回 `default`。"""
    parsed = parse_token(value)
    return default if parsed is None else parsed


def parse_flag(value):
    """严格判断：True/False，认不出的写法返回 None（不替调用方猜，也不替它报错）。"""
    return parse_token(value)