# XA · 电竞陪玩门店运营平台

XA 为多家电竞陪玩门店提供下单、派单、履约、售后与结算服务。每家店使用独立业务库，平台控制库管理门店目录、域名与授权。项目处于首版开发与联调阶段。

[产品需求](docs/prd/README.md) · [架构资料](docs/architecture/README.md) · [开发进度](docs/development/16-开发进度.md) · [验收清单](docs/development/32-业务开发与验收清单.md)

## 从一张订单理解系统

在 XA 的业务语境里，“老板”指购买服务的客户。一次服务涉及三个工作界面。

| 角色 | 在哪里操作 | 需要核对什么 |
|---|---|---|
| 老板 | 门店客户页面 | 挑选服务、预约、下单、查看进度、评价或申请售后 |
| 陪玩 | 门店陪玩页面 | 完成绑定、接单、提供服务、报单并核对收益 |
| 后台人员 | 运营管理后台 | 核验门店和岗位权限，处理调度、售后、资金审核与经营核算 |

一笔订单完成服务后，收益应付和实际到账可能发生在不同时间。复盘时先查订单及服务分段，再核对关联流水与原始凭证。提现经过门店客服初审和平台财务终审，付款结果未知时保留冻结状态。完整流程见[跨端业务状态与资金时序](docs/prd/30-跨端业务状态与资金时序.md)。

## 服务边界

- **租户。** 老板和陪玩通过门店域名进入。后端核对域名、身份和资源归属，门店上下文覆盖 API、WebSocket、缓存、文件和异步任务。平台权限与店内权限分别校验。
- **账目。** 人民币 1 元对应 10 店币。人民币收付以分记录，店币按该店账本精度解释。历史交易沿用原凭证单位，金额计算避免浮点数。详见[金额与统计口径](docs/prd/29-订单金额与统计口径.md)。
- **一致性。** 服务端核对请求标识，区分网络重试与业务冲突。门店写入在本店事务内完成，平台控制库和外部渠道分别核对结果。已入账差错通过补偿记录修正。

| 位置 | 主要职责 |
|---|---|
| [services/backend](services/backend/) | Django、DRF、Channels 与 Celery，处理权限、订单、资金和任务 |
| [fronted](fronted/) | React 与 TypeScript 三端工程，目录名沿用项目拼写 |
| [packages](packages/) | 共享包与[金额工具](packages/money/) |
| [deploy](deploy/README.md) | 本机容器、环境检查与部署资料 |
| [scripts](scripts/README.md) | 按场景运行工程检查 |

## 在隔离环境中开发

准备 Docker 客户端、Compose、Buildx 和 Colima。根目录使用 pnpm 9，`fronted/` 维护自己的 npm 锁文件。先阅读[本地环境说明](deploy/README.md)，确认使用专用的 `colima-xa-local` 和 `xa-docker-local`。

```bash
./deploy/dev.sh Up
./deploy/dev.sh Status
./deploy/dev.sh Verify --hmr
```

验证启动状态后，再按改动范围选择检查。后端可先运行 `./deploy/dev.sh Manage check`，前端使用 `./deploy/dev.sh TestFrontend`。并发与跨店隔离需使用已登记的测试数据库，具体场景见[测试策略](docs/development/10-测试发布与回滚.md)。本地测试避免接入真实客户、资金和消息接收人。

## 从开发到交付

`feature/*` 通过 PR 合入 `develop`。完成集成验证后由 `develop` 向 `main` 发起发布 PR。`legacy` 记录此前的稳定版本。镜像构建与远程部署分开管理，正式环境的资金、身份和渠道联调仍需业务验收。

- [剩余任务](docs/development/18-后端剩余任务盘点.md)记录已有证据和待验证项。
- [仓库布局](docs/architecture/repository-layout.md)与[贡献指南](CONTRIBUTING.md)说明模块归属和提交规则。
- [部署配置](deploy/compose/README.md)与[变更日志](CHANGELOG.md)用于复核发布范围。

## 许可

Copyright © 2026 青岛声浪传媒有限公司。All rights reserved.

项目原创代码、文档和设计受[专有许可](LICENSE)及相关书面授权约束。第三方组件、字体和素材的署名与授权见[第三方声明](THIRD_PARTY_NOTICES.md)。
