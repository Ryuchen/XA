# ADR 0005：测试隔离配置的唯一来源

- 状态：已采纳（2026-12-08，第 9 轮）
- 影响面：`services/backend/config/*_test_settings.py`、`*/test_*_settings.py`、CI 的 MySQL/双店/前端验收任务

## 背景

隔离测试要求三件事同时在位：不连 Redis、不共享缓存、多店场景保留门店命名空间。
迁移前每个 settings 模块自己抄一遍，于是：

- `config/test_settings.py` 只把 `CHANNEL_LAYERS` 换成内存，`STORE_CHANNEL_LAYER` 仍是生产
  settings 的 `channels_redis.core.RedisChannelLayer`——单测一旦走到构造门店 Channel 层的路径就连 Redis；
- 有的模块把两处都写了、有的只写一处、有的缓存带 `KEY_FUNCTION`、有的不带；
- `fronted_acceptance_settings.py` 先用 `STORE_CHANNEL_LAYER = CHANNEL_LAYERS['default']` 取值，
  **之后**才替换 `CHANNEL_LAYERS`——读代码很难看出谁生效。

这类问题在单测运行时不一定暴露（只有真的收发 Channel 消息才触发），属于「静默连上外部服务」的隐患。

## 决策

1. **唯一来源**：`services/backend/config/test_isolation.py` 提供五个帮手，
   单层后端与 Django 层字典分开命名：
   - `in_memory_channel_backend()` → 配 `STORE_CHANNEL_LAYER`
   - `in_memory_channel_layers()` → 配 `CHANNEL_LAYERS`（单店）
   - `store_channel_layers()` → 配 `CHANNEL_LAYERS`（多店，门店命名空间包装）
   - `store_isolated_cache()` → `CACHES`（LocMem + `stores.cache.make_key`）
   - `plain_isolated_cache(location=None)` → `CACHES`（单店；`location` 只用于同进程多配置区分）
2. **测试 settings 不再手写**这些字面量（`channels.layers.InMemoryChannelLayer`、
   `stores.cache.make_key`、`stores.channels.StoreChannelLayer`）。
3. **门店层后端显式给内存**，不许再写 `STORE_CHANNEL_LAYER = CHANNEL_LAYERS['default']`。
4. **例外**：`config/transport_test_settings.py` 故意用带前缀的 Redis 后端验证真实传输，
   在守卫里显式放行，并保留它自己的强校验（回环地址、密码、测试前缀）。

## 被否决的方案

- **把字典当常量共享**（`CHANNEL_LAYERS = STORE_CHANNEL_LAYERS`）：Django settings 是模块级字典，
  共享实例一旦有人原地修改就会互相污染；用函数每次返回新字典更安全。
- **靠注释约束**：第 8 轮已经证明文档约束不足以阻止复制粘贴，必须进守卫。
- **合并/删除 settings 文件**：33 个 settings 各自对应一种隔离身份（SQLite 快速、迁移链、
  单库 MySQL、双店 MySQL、前端验收、容器内回归、真实传输、SA14 证书），
  哪些能并需要先定测试矩阵，属待确认项（地图 4.6）。

## 一致性规则

- 新测试场景：`from config.test_isolation import ...` 取用，不新写字面量。
- 需要「真实外部服务」的测试 settings：显式写清连接对象与隔离前缀，并在守卫里登记例外。
- 改帮手签名/默认值：同步 `config/test_architecture_baseline.py::TestIsolationSettingsTest` 与本 ADR。
- 验证方式：改完打印各 settings 的 `STORE_CHANNEL_LAYER`/`CHANNEL_LAYERS`/`CACHES` 实际值，
  再跑一遍相关 app 与基线对比 `FAIL/ERROR` 名称集合（第 9 轮即靠此发现 `group_add` 回归）。