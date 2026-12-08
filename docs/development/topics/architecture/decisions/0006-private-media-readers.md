# ADR 0006：私有媒体读取判定按 app 登记

- 状态：已采纳（2026-12-08，第 10 轮）
- 影响面：`common/private_media.py`、`common/media_access.py`、`orders|users|wallet|chat/media_access.py`、四个 app 的 `apps.py`

## 背景

`common/private_media.py` 负责签发 15 分钟短期链接、校验签名、限制在 `MEDIA_ROOT` 内提供文件。
「谁可以看这份材料」原来写在同一文件的 `may_read()` 里，按模型 label 一串 if/elif 分派：

```
if label == 'orders.orderroommessageimage': ...
elif label == 'users.voicerecording': ...
elif label == 'wallet.providerreport': ...
...
```

后果（按独立复核核对过的实际口径）：

- 模块级只有 `console.permissions` 一处业务依赖（`stores.context`、`stores.media` 属基础设施）；
  `orders.applications`、`orders.rooms`、`users.recruitment_eligibility`、`wallet.store_card_*`、
  `chat.authorization`、`club_accounts.LegacyAccountMap` 都是 `may_read()` 函数内延迟导入。
  也就是说，这一轮的收益是「消除 1 处导入期耦合 + 判定局部性 + 新增材料不必改 common」，
  不是「消除 5 个 app 的导入期依赖」；
- 一个 app 增加新的私有材料字段，要改 `common` 里的分派；「改动局部性」被破坏；
- 一个 app 增加新的私有材料字段，要改 `common` 里的分派；「改动局部性」被破坏；
- 分派函数据 200 行，权限位、账号类型、业务周期、状态机混在一个函数里。

## 决策

1. **机制留在 common**：签名、有效期、指纹、`MEDIA_ROOT` 约束、图片类型嗅探、音频分段、
   `PRIVATE_FIELDS`（哪些字段私有）、续签接口都在 `common/private_media.py`。
2. **判定按 app 登记**：`common/media_access.py` 提供 `register_readers({'app.model': fn})` 与
   `reader_for(label)`；`may_read()` 只做账号状态前置检查，然后交给登记的函数。
   未登记 = 拒绝（fail closed）。
3. **判定函数放所属 app**：`orders/media_access.py`、`users/media_access.py`、
   `wallet/media_access.py`、`chat/media_access.py`，由各自 `AppConfig.ready()` 导入完成登记。
   `users/media_access.py` 接管原 `_may_read_application_voice`（SA05 试听凭证）。
4. **登记签名统一** `reader(account, obj, application_voice=None)`；类型不一致直接报错，
   不再靠调用方记得参数顺序。
5. **边界说明**：`common/private_media.py` 仍模块级 import `club_accounts`（4 个模块）与
   `stores.context`/`stores.media`；`club_accounts` 在守卫里被当作基础设施豁免，所以
   「common 不 import 业务 app」只在守卫白名单口径下成立。
6. **允许的延迟导入**：`users.voice_availability`、`orders.room_image_integrity`、
   `orders.staff_auditions`、`orders.rooms.message_role` 等仍在函数内导入——它们只影响
   请求期行为，不产生导入期耦合，也不会形成循环。

## 被否决的方案

- **把 `private_media.py` 整个搬进某个 app**：签发与文件服务是跨 app 的基础设施，
  搬进业务 app 只会让别的 app 反过来依赖它。
- **Django signal 注册**：`ready()` 里显式 import 更直白，出问题时堆栈清楚，不需要记住信号顺序。
- **保留分派但把业务函数 lazy import 进来**：只是把 import 藏起来，改动局部性没变好。

## 一致性规则

- 新增私有媒体字段：先在模型的 app 里写 `media_access.py` 判定函数并登记，再加到 `PRIVATE_FIELDS`；
  两边缺一个，`config/test_architecture_baseline.py::TestPrivateMediaRegistry` 会失败。
- 判定函数不得写在 `common/`：守卫用 AST 检查 `common/private_media.py` 的模块级导入。
- 判定函数返回值必须是布尔；无法判断时返回 `False`，不要抛异常（链接签发路径靠它决定是否给 URL）。
- 改判定逻辑要补/改对应用例：`common/test_private_media.py` 覆盖签发、续签、指纹变化、
  账号禁用、跨店、SA05 试听；业务侧用例见 `chat/test_reception.py`、`users/test_voice_recordings.py`、
  `wallet/test_wallet_precision_audit.py`、`stores/tests_admin_entry.py`。