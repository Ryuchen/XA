"""规范 JSON 与事实摘要：全后端唯一「把业务事实算成摘要」的入口。

## 为什么要集中

治理前（2026-12）后端有 106 处 `hashlib.sha256(json.dumps(...)).hexdigest()`，
分散在 100 个文件里，参数各不相同：有的 `sort_keys=True`、有的不写；
有的 `ensure_ascii=True`、有的 `False`；有的给 `separators`、有的用默认；
还有的加 `default=str` 或 `allow_nan=False`。同一份事实换个写法就得出不同
摘要，事后核对时无法从原始记录复算，违反「事实唯一，账实相符」。

集中到一处后，规范形式只有一种，新代码照默认写法就正确；历史上已经落库的
摘要通过下面几个兼容维度保持逐字节不变。

## 规范形式

```
摘要 = sha256(canonical_json(payload))
canonical_json = json.dumps(payload, sort_keys=True, ensure_ascii=True,
                            separators=(',', ':'))
```

`sort_keys` / `ensure_ascii` / `separators` 三项共同决定字节序列。**改任何一项
都会让已落库的摘要对不上**，因此调用处不允许自己拼 `json.dumps`，一律走本模块。
新增的防回归检查（`scripts/check_canonical_digest.py`）会拦住绕过。

## 兼容维度

下面几个开关只为「读出历史上按别的约定写下的摘要」而存在，新代码不要用。
每个开关都对应治理时实测存在的真实写法，改动会让历史记录无法复算：

- `ascii_safe=False`：payload 含中文时按 UTF-8 直出（对应 `ensure_ascii=False`）。
- `sorted_keys=False`：payload 里有嵌套字典，历史上按写入顺序序列化。
- `allow_nan=False`：证据行必须拒绝 NaN / Infinity，不能悄悄写成 `NaN`。
- `stringify_unknown=True`：payload 里有 Decimal / date 等非 JSON 类型，
  历史上按 `str()` 落库（对应 `default=str`）。
- `compact=False`：历史上用了 `json.dumps` 默认分隔符 `', '` / `': '`。

需要组合时逐项显式写出，不要在调用处拼 json 参数。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

#: 规范分隔符。紧凑形式不夹空格，是历史主流写法，也是新代码唯一该用的形式。
_COMPACT = (',', ':')

#: 默认分隔符（`json.dumps` 未指定时的样子）。只给 compact=False 的历史调用用。
_LOOSE = (', ', ': ')


def canonical_json(
    payload: Any,
    *,
    ascii_safe: bool = True,
    sorted_keys: bool = True,
    allow_nan: bool = True,
    stringify_unknown: bool = False,
    compact: bool = True,
) -> str:
    """把 payload 序列化成规范 JSON 字符串。

    参数含义见模块文档。除兼容维度外不要传其他 json 参数：想加新写法说明
    这里缺一个真实需求，应先改规范再改调用方。
    """
    kwargs: dict[str, Any] = {
        'sort_keys': sorted_keys,
        'ensure_ascii': ascii_safe,
        'separators': _COMPACT if compact else _LOOSE,
    }
    if not allow_nan:
        kwargs['allow_nan'] = False
    if stringify_unknown:
        kwargs['default'] = str
    return json.dumps(payload, **kwargs)


def digest(
    payload: Any,
    *,
    ascii_safe: bool = True,
    sorted_keys: bool = True,
    allow_nan: bool = True,
    stringify_unknown: bool = False,
    compact: bool = True,
) -> str:
    """把 payload 算成十六进制 sha256 摘要。默认即规范形式。"""
    raw = canonical_json(
        payload,
        ascii_safe=ascii_safe,
        sorted_keys=sorted_keys,
        allow_nan=allow_nan,
        stringify_unknown=stringify_unknown,
        compact=compact,
    )
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()
