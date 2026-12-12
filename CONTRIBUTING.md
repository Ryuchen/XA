# 贡献指南

开始前阅读 [AGENTS.md](AGENTS.md)，核对改动范围和未提交修改。默认后端负责三端接口、前端团队维护页面；用户明确指派前端任务时，可在授权范围内修改，不自行改变公共契约或重做全局视觉。契约变化仍由相关负责人确认。

## 源码与工具

- `fronted/boss`、`fronted/provider`、`fronted/admin`：三端 React 网页；`fronted/shared` 为共享模块。微信授权走公众号网页授权，不保留小程序桥接包。
- `services/backend`：Django REST、WebSocket、异步任务、业务测试和数据库结构迁移。
- `packages/money`：共享金额工具。旧 Vue/Sass 包保留供追溯，不纳入当前根 workspace。
- `deploy/dev.sh`：日常本机开发环境的统一入口。

Node.js 使用 22.12+。根工具使用 `package.json` 指定的 pnpm；三端使用独立 npm workspaces，安装依赖执行 `npm --prefix fronted ci`。不要混用锁文件或为整理目录覆盖前端源码。

## 开发与验证

仓库根目录执行 `./deploy/dev.sh Up|Status|Verify`。后端修改后使用 `RestartBackend`，代理修改后使用 `Reload`；三端与后端使用同一套本机 Docker 编排。资源准备与环境边界见 [deploy/README.md](deploy/README.md)。

局部前端变更按 [DESIGN.md](DESIGN.md) 验真实页面、受影响状态及定向检查。跨端共享改动或需要三端验证时，用 `./deploy/dev.sh TestFrontend` 跑类型检查、共享测试和三端构建。旧 `build:mini`、`style:check`、`release:check`、`build:release` 不作为现行入口。

后端使用隔离测试配置与独立数据库，按受影响业务选择真实接口、资金、权限、重试和并发测试。数据库迁移须保留；首次部署仍执行结构迁移和平台、门店配置初始化。本机开发库不清空或重建，不接触生产资金、真实客户和真实消息接收人。

## 分支与合并

只保留三种分支，不再另起前缀：

| 分支 | 用途 | 谁能写 |
| --- | --- | --- |
| `main` | 可发布状态。只接受来自 `develop` 的合并 | 不直接推送 |
| `develop` | 集成分支。所有改动的第一落点 | 通过 PR 合入 |
| `feature/<主题>` | 单个功能或修复，从 `develop` 拉出 | 负责人自己推送 |

流程固定为 `feature/<主题>` → PR 快速检查通过后合入 `develop` → 从 `develop` 向 `main` 提 PR → 完整 CI 通过后合并。见[各阶段检查范围](docs/development/10-测试发布与回滚.md#github-actions)。

- `main` 的合并只走 PR，`branch-policy` 作业只接受本仓库的 `develop`，并核对本次 PR 的四项完整回归结果。
- 合入 `develop` 后不自动跑全量。进入 `main` 的 PR 每次更新都要重新通过完整回归。
- 分支保护由仓库设置把关（required status checks），本地 `git push` 推不进 `main` 属正常现象，不是权限坏了。
- 一人小改也走这套流程。分支多不等于流程重，好处是「谁在什么时候把什么合进了可发布分支」永远查得到。

## 提交

提交遵循 Conventional Commits。每个 PR 说明行为变化、验证结果和未覆盖边界，不把构建成功写成业务验收通过。不要提交密钥、`.env`、数据库、上传文件、日志、虚拟环境或构建产物。

清理旧代码时先核对实际调用和现有修改；与已删除端相关的脚本可能已改成 React 契约测试，不能仅凭文件名批量删除。历史部署与旧产品资料不能用来覆盖最新产品约定。
