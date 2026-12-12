# Batch 2+ 推进台账与双谱系分支谱图

> 历史专项记录。工位、分支、在途标记和清理计划仅对应当时版本，不作为新任务或操作授权。查看[合入情况](README.md)和[当前开发安排](../16-开发进度.md)。

> **台账元数据**
> - **父项 / 任务**：XA #52（父项 #29），承接 [01-baseline-inventory-and-task-pool.md](01-baseline-inventory-and-task-pool.md)
> - **公共分叉基线**：`Ryuchen/xa-52-inventory @ 4265b51d70071344ae4feedaca34358d5f1d9bbe`
> - **当前文档槽位**：`Ryuchen/xa-52-governance-docs`（仅写入 `docs/development/architecture-governance/**`，本地提交，不跨线合并、不推送、不发 PR、不部署）
> - **关联文档**：[ADR 0001](adr/0001-governance-guardrails-and-dual-lineage.md) · [ADR 0002](adr/0002-frontend-loading-lifecycle-ownership.md) · [ADR 0003](adr/0003-admin-dispatch-narrowing-and-runtime-cycles.md) · [12 域剩余范围审计与合流验证方案](03-remaining-scope-and-combined-validation-plan.md)

> [!IMPORTANT]
> **双谱系隔离、QA 分级与合流门禁声明**：
> 1. 自 `4265b51d` 起，**后端候选谱系**与**前端候选谱系**在各自独立的本地分支串行推进；本台账**严格按精确 SHA 与回执 ID 区分「已通过独立 QA（`Done+QA`）」、「待最终裁决（`Pending Final Verdict`）」与「仅实现 / 进行中 / 待独立 QA（`In-Progress` / `Pending-QA`）」**，不将待决合流或待 QA 候选视作已验证定案。
> 2. 任一分支上的**独立 QA 通过**仅证明该分支在其所属谱系基线上的局部正确性，**不等同于**最新双端合流验证通过。目前**最新已收终 combined QA receipt for `a1f288b8 + 0605aa5d` on `4265b51d`: `msg_7843b466d9ec` / `#52 e843`**：Assembly/static/targeted BE (`128/130`, 2 MySQL skips)/FE (`622/622`, `383` lint, `3/3` builds)/frozen `28-of-33` contracts (`22/22` producers, `30` Node assertions) ALL PASS; `107 BE + 284 FE = 391` disjoint paths; `5,155` tracked files verified; preserves raw strict-offline full SQLite gate FAIL (`7,512` discovered, `7,347` executed, `677` failures / `417` errors / `2,005` skipped). Keep the #52 e768 prebound supplement strictly separate. **P4 Boss community decomposition `5027cf43` QA PASS** via `msg_8c8de7366d1a`（证据日志 `#52 e847`（正式验收）与 `#52 e845`（7 个精确 P4 Chrome/Django 重放 on `5027cf43 + a1f288b8`）），post-P4 CheckinPage reload recovery narrow fix (`#52 e826`/`e827` + `#52 e844`) assigned to `bot:共享研发·界面`. 前端谱系现已将 **成员设置 `#operation-birthday` 草稿窄修（`Ryuchen/xa-52-member-settings-draft @ 0605aa5d34fd0d66257105c837acfe1d88daf6c2`，父提交 `0ff70ecd`）**推进为 **独立 QA PASS**（**`msg_9799f5ff0603`**，仅离线 DOM/Mock API 套件；Chrome/Django 实证另记于 `#52 e770`/`e780`）。前端末端已推进至 **`185db50420977002b61147c8dc6f1c3cdde68cc4`**（branch `Ryuchen/xa-52-boss-checkin-hydration`, chain `5027cf43 → 4c1dc122 → 478d33c8 → 185db504`; 2 files changed: `CheckinPage.tsx` +23/-10, `community-decomposition.test.ts` +418/-29, 346 lint, 648/648 tests, 3/3 builds）QA PASS via `msg_77bc24115129`（证据日志 `#52 e881` / `e891`），另附 real-Django/cross-date/makeup evidence `#52 e866` / `e867` / `e868` / `e872` / `e873`，保留 same-cycle checkin:<business cycle> key、无 expected_date filter、requestScope without todayDate、5027cf43/4c1dc122/478d33c8 negative controls。Final Combined QA settled verdict for `a1f288b8 + 185db504` on `4265b51d`: **`msg_c0ce3d80f788` / `#52 e962`**：Disjointness & static/targeted gates PASS（107 BE / 324 FE / 7 Docs disjoint paths (0 pairwise overlap, 0 migration paths), 5,195 tracked files verified, 27/27 architecture guards, 127 layering edges (0 new), 6 digest ratchets, makemigrations dry-run clean, Ruff & node --check scripts/asgi-chat-network.cjs PASS, 128/130 targeted SQLite + 2 MySQL row-lock skips）；Frontend gates PASS（4/4 typecheck, 346 lint (0 new, 0 no-floating-promises), raw first attempt 644+1 ENOTEMPTY (people-deposit-dialog.test.ts admin/node_modules/.vite/deps) preserved + isolated retry 648/648 PASS (0 skips), 3/3 builds, 0 runtime SCCs）；Frozen 28/33 contracts PASS（22/22 Django fixture producers, 30 Node assertions across 28 unique contracts; 5 legacy deferred assumptions preserved separately）；Exact final checkout 3/3 and one debit: `#52 e925`。Separate final-pair 165-case prebound supplement: `#52 e885` matching e768 IDs。Strict-offline full SQLite raw gate FAIL explicitly preserved: 7,512 discovered, 7,347 executed, 677 failures / 417 errors / 2,005 skipped; vs msg_7843b466d9ec: 949->949 frozen, 0->0 non-frozen business failures, 89->89 sandbox LiveServer bind PermissionErrors, 165->165 unexecuted bodies UNVERIFIED. Final Local Pre-Release Check CONFIRMED (`msg_a05993953849`)：Linear lineages from 4265b51d (BE 8 commits to a1f288b8, FE 32 commits to 185db504, Docs on xa-52-governance-docs), clean primary checkout, rollback anchor develop/origin/develop @ 6f7337deaa1607e1cdc412416f9df27925b0993e untouched, Ryuchen/develop untouched at 68d83cad, #38 canceled & excluded, release-side standalone smoke on a1f288b8 (116 ran: 115 pass + 1 conditional skip; #51 dual-store 5/5 OK). Explicitly preserve all UNVERIFIED environment boundaries gated before any merge/push/PR/deploy: real MySQL/Redis on combined snapshot, 165 sandbox-blocked LiveServer bodies, remote GitHub Actions/Node 22 CI, and explicit owner merge/release approval.
> 3. 任何将双谱系合流、合并回基线、推送远端、提 PR 或部署的行为，均必须由 **Owner 单独审批** 后方可放行（`#38` 维持 `Canceled`）。

---

## 1. 公共根基与基线锚点

| 节点 | 分支 / 标识 | 完整提交 SHA | 说明与状态 |
| --- | --- | --- | --- |
| **共享上游主开发根** | `develop` / `origin/develop` | `6f7337deaa1607e1cdc412416f9df27925b0993e` | 保持未改；`Ryuchen/develop @ 68d83cad` 未触碰；`#38` 维持 `Canceled` 状态。 |
| **#51 本地待合并候选** | `Ryuchen/xa-51-base` | `767fa7445e8d4a05bf61065a8edf138575788283` | 在 `6f7337de` 之上新增 2 项后端双店试用流程与幂等测试（`+2 backend dual-store trial & idempotency tests`）；Base / UI / QA / Release 本地均 PASS，尚未合入 `develop`。 |
| **#52 Batch 1 只读盘点** | `Ryuchen/xa-52-inventory` | `4265b51d70071344ae4feedaca34358d5f1d9bbe` | 新增 2 份治理文档（`README.md` 与 `01-baseline-inventory-and-task-pool.md`），零业务代码或配置改动；为后续双谱系及本文档槽位的共同父基线。 |
| **#52 文档治理槽位** | `Ryuchen/xa-52-governance-docs` | 基于 `4265b51d`（经 `34cd185e` 推进） | 仅更新 `docs/development/architecture-governance/**`，与全部代码切片 100% 目录互斥。 |

---

## 2. 双谱系分支祖先图（Backend vs Frontend）

两条候选谱系共享同一上游祖先链 `6f7337de → 767fa744 → 4265b51d`，其后完全分叉、各自串行演进、互不包含对方提交：

```text
develop / origin/develop @ 6f7337deaa1607e1cdc412416f9df27925b0993e
  └── [xa-51-base] Ryuchen/xa-51-base @ 767fa7445e8d4a05bf61065a8edf138575788283
        └── [Batch 1] Ryuchen/xa-52-inventory @ 4265b51d70071344ae4feedaca34358d5f1d9bbe
              │
              ├─── [文档槽位] Ryuchen/xa-52-governance-docs (仅 docs/development/architecture-governance/**)
              │
              ├─── 【后端候选谱系 — 已通过独立 QA 末端：a1f288b8】
              │      └── [Slice 1] Ryuchen/xa-52-slice1-ci @ 81a171cf1f8ec976a41758f352554fcdfe57a4a5 (Done+QA)
              │            └── [Slice 8] Ryuchen/xa-52-slice8-notices @ 5074712411ddb5cecd2cecff3af5928683d7668a (Done+QA +loopback 3/3)
              │                  └── [Slice 5(BE)+6] Ryuchen/xa-52-slice6-canonical @ d79dd841fdf0ff85aab2cea3c661e35e54571a0c (Done+QA)
              │                        └── [Slice 12] ba8a29614955d26df20bc22c5bef58f0df29b9e1 (Done+QA · 含日志审计零改动结单)
              │                              └── [契约夹具 #1] fe6e8f9992c164f5c4aeb7736d28fe69709d5bfa (Done+QA msg_7d5571040447)
              │                                    └── [契约夹具 #2] Ryuchen/xa-52-contract-fixtures @ 45fad9051d9cb0d79db5b05cf1fb1e1b96adc4f9 (Done+QA msg_970bf03364f8)
              │                                          └── [MySQL 夹具] Ryuchen/xa-52-mysql-fixtures @ a3cbeb7df46fe5ff7558e031ff31a2a91f4b6ffd (Done+QA msg_8990735a7967 · #52 e657)
              │                                                └── [ASGI Chat 驱动] Ryuchen/xa-52-redis-chat-driver @ a1f288b88fa3d206652a1629e050da55580138ba (已验末端 · Done+QA msg_9861a972e804 · #52 e738)
              │
              └─── 【前端候选谱系 — 已通过独立 QA 末端：0605aa5d；进行中：xa-52-p3-catalog】
                     └── [Slice 2] Ryuchen/xa-52-slice2-shared @ 3d5d0018d7fb1cb7b0ca2f158a674f35331569b4 (Done+QA)
                           └── [Slice 3] Ryuchen/xa-52-slice3-ui-dedup @ 3be85ff66c6bf65021ab26c2328f12126c0156d0 (Done+QA)
                                 └── [Slice 4+5(FE)] 3e8f640ef642261f2564e2b57c1cec94a96297a4 (Done+QA)
                                       └── [Slice 7] 820eaf88 -> 33f7f59bda7f6169ea58106a7485c0c367c8b8c2 (Done+QA · msg_6941b929d6bb)
                                             └── [Slice 10A] aa6548a48931aaf4731a552bb98bf8f50a2ab753 (Done+QA · msg_fe3c394f1934 §A)
                                                   └── [Slice 9] 4fca868a70719d66f502928c5a1a5c94d84a788f (Done+QA · msg_1f25a38c7c10)
                                                         └── [Slice 11A] 8118b2502c76f10c8c62dde1856975ac91ae7b02 (Done+QA · msg_85265e9673aa)
                                                               └── [Slice 10B] 7bf4a523c405bb1cc1fa27adc6edb51ad9f34897 (Done+QA · msg_919cd0bc31e3)
                                                                     └── [Slice 11B] b959df060accdf01f56c470d7f119a8b0c0e0e72 (Done+QA · msg_9f5538e9c680)
                                                                           └── [Loading Lifecycle] Ryuchen/xa-52-loading-lifecycle @ f13bd87c01671bace4ee77ab0d09b832100b9662 (Done+QA · msg_589c7af1548d §A)
                                                                                 └── [Slice 11C] Ryuchen/xa-52-slice11c-admin-orders @ 7abe1201857b7c4d00829aac2d99ee24b74f48d2 (Done+QA · msg_2a737794dbf0)
                                                                                       └── [Slice 11D] Ryuchen/xa-52-slice11d-provider-orders @ 11b2ed8f4d00a79b95f4ffd8572640eb37d45d0e (5bd8b7ab->11b2ed8f · Done+QA · msg_ad38ba07ee0e)
                                                                                             └── [Admin Dispatch] Ryuchen/xa-52-admin-dispatch-notice @ b99a2760516a5e6159fa257dec0f293ebf698e3c (Done+QA · msg_45138f16f33e)
                                                                                                   └── [Boss Cycle] Ryuchen/xa-52-boss-checkout-cycle @ d2d13c81ce2204ef4de95180a375a22398c9a741 (ef999a0c->d2d13c81 · Done+QA · msg_9160e94eeb1e · #52 e656)
                                                                                                         └── [Admin Narrowing] 4309c3b81130e0f21357ae1099774909555e17f2 (Done+QA · msg_c5f3758a612c · #52 e657)
                                                                                                               └── [Page-Boundary Guards] 27072a2d76796d153b72f53c819a7d76fceb1638 (Done+QA · msg_f29bc09e9377)
                                                                                                                     └── [DOM-Fixture Dedup] 9dfa869e225db85c0a7c881eee72a456bb129775 (Done+QA · msg_464941b8ed17)
                                                                                                                           └── [People Deposit Dialog] Ryuchen/xa-52-people-deposit-dialog @ 7ca00d05c95a6da224590df490452806dc01682e (Done+QA · msg_2491e6797f81 · #52 e723)
                                                                                                                                 └── [P1 People 拆分] Ryuchen/xa-52-p1-people @ 271d2331a71ab98329e211745944aef6940d6e7a (Done+QA · msg_f7e87769a9c4 · #52 e742)
                                                                                                                                       └── [P2 Claims 预填] Ryuchen/xa-52-p2-claims-prefill @ d09360ebab4e1ddc1c1de511e875a15bb8c43cc7 (Done+QA · msg_6dcfbe2df2a8 · #52 e760 + #52 e753)
                                                                                                                                             └── [P2 Operations 拆分] Ryuchen/xa-52-p2-operations @ 0ff70ecdb657e5de0a4b630cce544e057e7a70aa (Done+QA · msg_96b51fe64bff · #52 e783 + #52 e776)
                                                                                                                                                   └── [成员设置窄修] Ryuchen/xa-52-member-settings-draft @ 0605aa5d34fd0d66257105c837acfe1d88daf6c2 (Done+QA · msg_9799f5ff0603 · Chrome/Django 见 #52 e770/e780)
                                                                                                                                                         └── [P3 Catalog 拆分] Ryuchen/xa-52-p3-catalog @ 3e696363 (Done+QA · msg_62e341b64e45 + #52 e814 replay)
                                                                                                                                                           └── [玩法筛选修复] Ryuchen/xa-52-gameplay-filter @ 579dee96 (Done+QA · msg_1745b7fd72ef + #52 e820/e824)
                                                                                                                                                             └── [Boss lottery markup fix] Ryuchen/xa-52-boss-lottery-fix @ 8c30c0b3 (已验前端末端 · Done+QA · msg_1c83e706a7ab + #52 e836/e842)
                                                                                                   └── [P4 boss community decomposition QA PASS] Ryuchen/xa-52-p4-boss-community @ 5027cf4351609bf509d79348cf34cf5560761375 (QA-PASS via msg_8c8de7366d1a, evidence #52 e847 formal + #52 e845 browser replays)
```

| 谱系 | 已通过独立 QA 祖先链 | 已验末端 | 进行中 / 待 QA 延伸（未定案） | 合流状态 |
| --- | --- | --- | --- | --- |
| **后端候选谱系** | `6f7337de → 767fa744 → 4265b51d → 81a171cf → 50747124 → d79dd841 → ba8a2961 → fe6e8f99 → 45fad905 → a3cbeb7d → a1f288b8` | `a1f288b8` | 无待 QA 后端分支（`a1f288b8` 附 WSL/Docker 本地未验标注；`a3cbeb7d` 附 `#52 e684` API 契约基线） | **最新已结单合流**：`a1f288b8 + 271d2331`（**`msg_5e06516a7c03` / `#52 e767`**，`107 BE + 266 FE = 373` 条不相交路径、`5,137` 文件，组装/静态/定向 BE `128/130`/FE `609/609`/28-of-33 契约全 PASS，显式保留原始严格离线全量 SQLite FAIL 及与前轮 `msg_ab8950b0be64` / `#52 e751` 计数对比 `949->949` / `0->0` / `89->89` / 原始 run 内 `165` 未执行；并与独立预绑定补充 **`#52 e768`** 严格分列）；**最新已收终 combined QA receipt for `a1f288b8 + 0605aa5d` on `4265b51d`: `msg_7843b466d9ec` / `#52 e843`**：Assembly/static/targeted BE (`128/130`, 2 MySQL skips)/FE (`622/622`, `383` lint, `3/3` builds)/frozen `28-of-33` contracts (`22/22` producers, `30` Node assertions) ALL PASS; `107 BE + 284 FE = 391` disjoint paths; `5,155` tracked files verified; preserves raw strict-offline full SQLite gate FAIL (`7,512` discovered, `7,347` executed, `677` failures / `417` errors / `2,005` skipped). Keep the #52 e768 prebound supplement strictly separate. |
| **前端候选谱系** | `6f7337de → 767fa744 → 4265b51d → 3d5d0018 → 3be85ff6 → 3e8f640e → 820eaf88 → 33f7f59b → aa6548a4 → 4fca868a → 8118b250 → 7bf4a523 → b959df06 → f13bd87c → 7abe1201 → 11b2ed8f → b99a2760 → d2d13c81 → 4309c3b8 → 27072a2d → 9dfa869e → 7ca00d05 → 271d2331 → d09360eb → 0ff70ecd → 0605aa5d → 3e696363 → 579dee96 → 8c30c0b3` | `185db50420977002b61147c8dc6f1c3cdde68cc4`（branch `Ryuchen/xa-52-boss-checkin-hydration`, chain `5027cf43 → 4c1dc122 → 478d33c8 → 185db504`; 2 files changed: `CheckinPage.tsx` +23/-10, `community-decomposition.test.ts` +418/-29, 346 lint, 648/648 tests, 3/3 builds）| **P4 Boss community decomposition `5027cf43` QA PASS** via `msg_8c8de7366d1a`（证据日志 `#52 e847`（正式验收）与 `#52 e845`（7 个精确 P4 Chrome/Django 重放 on `5027cf43 + a1f288b8`）），post-P4 CheckinPage reload recovery narrow fix (`#52 e826`/`e827` + `#52 e844`) assigned to `bot:共享研发·界面`. Frontend tip advanced to **`185db504`** QA PASS via `msg_77bc24115129`（证据日志 `#52 e881` / `e891`），另附 real-Django/cross-date/makeup evidence `#52 e866` / `e867` / `e868` / `e872` / `e873`, keeping same-cycle checkin:<business cycle> key, no expected_date filter, requestScope without todayDate, and 5027cf43/4c1dc122/478d33c8 negative controls. **Final Combined QA settled verdict for `a1f288b8 + 185db504` on `4265b51d`: `msg_c0ce3d80f788` / `#52 e962`**: Disjointness & static/targeted gates PASS (107 BE / 324 FE / 7 Docs disjoint paths (0 pairwise overlap, 0 migration paths), 5,195 tracked files verified, 27/27 architecture guards, 127 layering edges (0 new), 6 digest ratchets, makemigrations dry-run clean, Ruff & node --check scripts/asgi-chat-network.cjs PASS, 128/130 targeted SQLite + 2 MySQL row-lock skips); Frontend gates PASS (4/4 typecheck, 346 lint (0 new, 0 no-floating-promises), raw first attempt 644+1 ENOTEMPTY (people-deposit-dialog.test.ts admin/node_modules/.vite/deps) preserved + isolated retry 648/648 PASS (0 skips), 3/3 builds, 0 runtime SCCs); Frozen 28/33 contracts PASS (22/22 Django fixture producers, 30 Node assertions across 28 unique contracts; 5 legacy deferred assumptions preserved separately). Exact final checkout 3/3 and one debit: `#52 e925`. Separate final-pair 165-case prebound supplement: `#52 e885` matching e768 IDs. Strict-offline full SQLite raw gate FAIL explicitly preserved: 7,512 discovered, 7,347 executed, 677 failures / 417 errors / 2,005 skipped; vs msg_7843b466d9ec: 949->949 frozen, 0->0 non-frozen business failures, 89->89 sandbox LiveServer bind PermissionErrors, 165->165 unexecuted bodies UNVERIFIED. **Final Local Pre-Release Check CONFIRMED (`msg_a05993953849`)**: Linear lineages from 4265b51d (BE 8 commits to a1f288b8, FE 32 commits to 185db504, Docs on xa-52-governance-docs), clean primary checkout, rollback anchor develop/origin/develop @ 6f7337deaa1607e1cdc412416f9df27925b0993e untouched, Ryuchen/develop untouched at 68d83cad, #38 canceled & excluded, release-side standalone smoke on a1f288b8 (116 ran: 115 pass + 1 conditional skip; #51 dual-store 5/5 OK). Explicitly preserve all UNVERIFIED environment boundaries gated before any merge/push/PR/deploy: real MySQL/Redis on combined snapshot, 165 sandbox-blocked LiveServer bodies, remote GitHub Actions/Node 22 CI, and explicit owner merge/release approval. | 合流检查点已推进至 `a1f288b8 + 185db504`，前端末端 `185db504` QA PASS via `msg_77bc24115129`（证据日志 `#52 e881` / `e891`）。

---

## 3. 分切片详细台账（Slice Ledger）

### 3.1 后端候选谱系（Backend Candidate Lineage）

#### Backend-1：Slice 1 — CI 快速架构守卫门禁

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice1-ci @ 81a171cf1f8ec976a41758f352554fcdfe57a4a5` |
| **父提交（Base SHA）** | `4265b51d70071344ae4feedaca34358d5f1d9bbe`（`Ryuchen/xa-52-inventory`） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与调用方处理** | `.github/workflows/ci.yml` 仅增加 `+4L` 阻断式步骤，将 `config.test_architecture_baseline` 纳入快速 `backend` job（无生产代码、无调用方迁移、无删除项、零迁移）。 |
| **精确验证命令与取舍** | 确切验证命令为：`python manage.py test config.test_architecture_baseline --settings=config.test_settings --noinput`。注意纯 `python -m unittest` 会因 Django 未初始化而报 **5 处 `AppRegistryNotReady` 错误**；同时 QA 实测耗时约 **15s（14.974s）**，因此本切片承诺为「~15s 快速阻断门禁」，而非「10s 内保证」。详见 [ADR 0001 §决策(a)](adr/0001-governance-guardrails-and-dual-lineage.md)。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_4e79f3914fb1`）：`actionlint` 1.7.12 检查无告警；`23/23` 项测试在 **14.974s** 内全部通过；网络与写操作均被隔离拒绝。 |
| **剩余风险与未验证边界** | 仅在本地隔离环境验证工作流语法与测试执行，**远端 GitHub Actions runner 尚未验证**；`known-failing-tests.txt` 与其余非阻断 job 仍留归 D-06。 |
| **Owner 合入门禁** | 已纳入后端完整谱系 `ba8a2961`；合流前需在远端 GitHub Actions PR runner 复核一次绿灯并经 Owner 批准。 |

#### Backend-2：Slice 8 — `site_messages/delivery.py` 通知投递深模块提取（零迁移）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice8-notices @ 5074712411ddb5cecd2cecff3af5928683d7668a` |
| **父提交（Base SHA）** | `81a171cf1f8ec976a41758f352554fcdfe57a4a5`（`Ryuchen/xa-52-slice1-ci`） |
| **当前状态** | `Done+QA`（独立 QA PASS + 回环 LiveServer 补充复核 PASS） |
| **变更、调用方迁移与删减** | 合计改动 **42 个文件**（`+2721/-1623`，净计 `+1098 LOC`）：<br>1. 提取统一深模块 `services/backend/site_messages/delivery.py`（`276L`）及单元测试 `test_delivery.py`（`289L`）；<br>2. 新增 `38L` AST 守卫防止 `*_notice.py` 回退手写投递骨架；<br>3. 迁移 **39 个 `*_notice.py`**，**移除 39 份重复的 `transaction.atomic` + `notify` + `save` 投递骨架**，各模块仅保留来源校验与业务字段拼装；<br>4. **零数据库迁移**（保留 51 张通知表结构不变）。<br>*注*：总行数净增 `+1098` 来自新增 `276L` 深模块、`289L` 单测、`38L` AST 守卫以及 39 个 `*_notice.py` 的多行参数格式化（详见 [ADR 0001 §决策(c)](adr/0001-governance-guardrails-and-dual-lineage.md)）。 |
| **备选方案与取舍** | 备选方案为同步合并 `site_messages/models.py` 的 51 张同构通知表及 27 条 Celery Beat 恢复任务，但涉及不可逆数据库迁移与全量恢复开关回归（已明确隔离为延后项 D-02）。选择零迁移深模块先统一行为与日志契约，风险可控。 |
| **验证与独立 QA 证据** | 1. 独立 QA **PASS**（`msg_555a9c050b07`，日志 `/tmp/xa-52-slice8-qa.JCcyYXhM`）：全量静态检查、零迁移校验与 `41+1` 项非 LiveServer 测试通过；<br>2. 补充仅限回环地址（loopback-only）的 LiveServer 重跑 **3/3 PASS**，耗时 **1.682s**（`msg_b6e854a2f8cb`，预绑定 `127.0.0.1:19178`，日志 `/tmp/xa-52-slice8-qa.JCcyYXhM/loopback.log:569-581`）。 |
| **剩余风险与未验证边界** | **SQLite 环境下未验证 MySQL 行级锁（`select_for_update`）与真实并发投递竞争**；51 张同构表与 27 条恢复任务仍按 D-02 保持现状。 |
| **Owner 合入门禁** | 合流前须补充 MySQL 行锁/并发投递专项回归（`TestMySQL`），并由 Owner 审批合入与发布。 |

#### Backend-3：Slice 5(BE)+6 — `COIN_UNIT` 收口与 AST 规范摘要守卫

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice6-canonical @ d79dd841fdf0ff85aab2cea3c661e35e54571a0c` |
| **父提交（Base SHA）** | `5074712411ddb5cecd2cecff3af5928683d7668a`（`Ryuchen/xa-52-slice8-notices`） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更、调用方迁移与删减** | 合计改动 **34 个文件**（`+809/-142`）：<br>1. **Slice 5(BE)**：将 `orders/refund_math.py` 与 `orders/points_redemption_math.py` 中重复定义的 `COIN_UNIT` 统一收敛到 `wallet.money.LEGACY_COIN_UNITS`；<br>2. **Slice 6**：将 `scripts/check_canonical_digests.py` 从单行正则升级为 **AST 数据流守卫**，建立 **6 处显式例外棘轮**（对应 `DjangoJSONEncoder` 与腾讯云 TC3 线序等必须保留的专用编码）；<br>3. 将分布于 **28 个模块**的 **40 处**此前绕过单行守卫的拆行 `json.dumps` 摘要 / HMAC 调用迁移至 `common.canonical_json`（保持字节完全等价）；<br>4. 新增字节等价测试与 AST 守卫测试，**零数据库迁移**。 |
| **备选方案与取舍** | 备选方案包括：(1) 仅修补更复杂的正则（仍易被多行赋值或中间变量绕过）；(2) 强行把 6 处 `DjangoJSONEncoder` / TC3 线序一并改写为默认规范 JSON（会直接改变外部签名或历史凭证字节输出）。最终采纳 AST 流分析 + 6 处显式棘轮策略，并逐点以字节等价测试锁定历史指纹（详见 [ADR 0001 §决策(b)](adr/0001-governance-guardrails-and-dual-lineage.md)）。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_0794def5d477`，日志 `/tmp/xa-52-slice6-qa.jrSliMD0`）：<br>- 摘要守卫：**0 违例**（`40` 处迁移 + `6` 处棘轮）；<br>- 模块分层守卫：**127/127** 通过；<br>- `ruff` 检查：**34/34** 文件通过；<br>- 迁移检查：双端 `makemigrations --check --dry-run` 均干净；<br>- 定向单测：**63/63** 项在 **15.588s** 内通过（此前 Worker 侧自验 175/175 亦通过）。 |
| **剩余风险与未验证边界** | 6 处棘轮例外需在长期评审中守住只减不增边界；尚未在 MySQL 实库及与前端谱系合流分支下联测。 |
| **Owner 合入门禁** | 独立 QA 已结单 PASS；需随后端完整谱系 `ba8a2961` 进入隔离合流预演并由 Owner 审批。 |

#### Backend-4：Slice 12 — `config/*settings*.py` 测试配置继承链收口（后端谱系末端）

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `ba8a29614955d26df20bc22c5bef58f0df29b9e1` |
| **父提交（Base SHA）** | `d79dd841fdf0ff85aab2cea3c661e35e54571a0c`（`Ryuchen/xa-52-slice6-canonical`） |
| **当前状态** | `Done+QA`（独立 QA PASS；后端候选谱系到此全部 QA 闭环） |
| **变更、调用方迁移与删减** | 合计改动 **27 个文件**（`+464/-204`）：将碎片化的 `*settings*.py` 测试配置继承链收敛为共享基类/参数化组合，同时完整保留 **39/39** 个历史 settings 模块导入路径兼容，并扩展守卫防止新增纯克隆微调配置文件；清理 3 个 beat settings 文件内部的临时变量 `PRODUCTION_SCHEDULE`（经全仓排查为 `0` 外部调用方）。 |
| **备选方案与取舍** | 备选方案为直接删除 39 个旧 `*settings*.py` 入口路径并强改所有测试脚本与命令；但那样会破坏现有测试命令和 CI/脚本引用。选择先收口共享基类与守卫、同时保持 39/39 旧模块名解析等价，实现零破坏平滑收敛。 |
| **验证与独立 QA 证据** | 1. 独立 QA **PASS**（`msg_a0124cf61795`，日志 `/tmp/xa-52-slice12-qa.910wD47W`）：<br>- 定向测试：**70/70** 项在 **22.712s** 内通过；<br>- 迁移检查：双端 `makemigrations` 均干净；<br>- 静态与守卫：`ruff` **27/27** 通过、分层守卫 **127/127** 通过、规范摘要守卫干净；<br>- 有效配置等价性核验：**39/39** 个历史 settings 模块全部解析成功，其中 **38/39** 与 `d79dd841` 相比**有效配置值为零差异**，仅 `fronted_acceptance_settings` 因随机 `mkdtemp MEDIA_ROOT` 存在预期路径差异。<br>2. **等价复核补充报告（`msg_6f731fcc4e06`）**：跨 **37 个模块**执行 **74 对**成对配置比对，**0 导入失败**，**100% 保留配置值与 `CELERY_BEAT_SCHEDULE` 完全等价**；确认 `PRODUCTION_SCHEDULE` 全仓 **0 外部调用方**（仅为 3 个 beat settings 文件内部临时变量，属于可接受的良性清理）。 |
| **剩余风险与未验证边界** | **实库 MySQL、Redis 及完整容器套件尚未在该分支上实测**；仍未与前端谱系合流联测。 |
| **Owner 合入门禁** | 后端候选谱系已于 `ba8a2961` 闭环；进入正式合流前须补齐合流预演、MySQL/Redis/容器验证并获 Owner 批准。 |

#### Backend-5（只读审计结单）：后端日志与敏感链接脱敏专项审计（零改动关闭）

| 台账项 | 记录内容 |
| --- | --- |
| **工作树 / 调度标识** | `xa-52-logging-audit @ ba8a2961`（`dispatch:ctx_c49cacea9bbd`，**0 代码改动**） |
| **审计范围** | `common/logging_utils.py`、`config/settings.py` `LOGGING` 配置、`wallet/income.py`、`site_messages/tasks.py`、`stores/tasks.py`，以及全仓 `assertLogs` 测试与日志采集器契约。 |
| **核查结论** | **确认零代码改动洁净结单（Clean No-Edit Determination）**：<br>1. 涉事位置发出的是非资金（non-money）`WARNING`/`ERROR` 诊断日志，使用模块 `__name__` logger，且已被 `assertLogs` 单测与采集器 schema 契约严格锁定；<br>2. 全局 `PlainLogFormatter` 与 `JsonLogFormatter` 均已自动对输出应用 `redact_sensitive_urls` 脱敏。<br>因此，**在未定义新的非资金结构化日志契约并迁移 `assertLogs` 测试之前，不存在等价的安全收敛空间**；该项延后处理。 |

#### Backend-6：契约夹具补齐 #1 — `XA_TRANSFERRED_ORDER_JSON` 实库夹具生成

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `fe6e8f9992c164f5c4aeb7736d28fe69709d5bfa` |
| **父提交（Base SHA）** | `ba8a29614955d26df20bc22c5bef58f0df29b9e1`（Slice 12） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 纯测试与夹具生成改动（`+140L`）：新增 `test_transferred_order_contract.py` 以生成并注入 `XA_TRANSFERRED_ORDER_JSON` 实时契约夹具，零生产代码、零数据库迁移。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_7d5571040447`）：在 **3 组前后端配对**（`fe6e8f99+aa6548a4`、`ba8a2961+aa6548a4`、`fe6e8f99+b959df06`）上全部验证通过。 |
| **Owner 合入门禁** | 需随后端最新末端 `45fad905` 一并重跑最新版隔离合流预演，并待 Owner 审批合入。 |

#### Backend-7：契约夹具补齐 #2 — `recording_id` 夹具生产者更新（后端已通过独立 QA 末端）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-contract-fixtures @ 45fad9051d9cb0d79db5b05cf1fb1e1b96adc4f9` |
| **父提交（Base SHA）** | `fe6e8f9992c164f5c4aeb7736d28fe69709d5bfa`（`XA_TRANSFERRED_ORDER_JSON`） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 仅在 `scripts/fronted-provider-contracts.mjs` 与 `test_provider_flow_response_lost.py` 更新夹具生产者的 `recording_id`（`+31/-7`），打通 `XA_TEAM_APPLICATION_LOST_HTTP` 与 `XA_TEAM_DETAIL_LOST_HTTP`；**零生产代码、零断言放宽、零数据库迁移**。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_970bf03364f8`）：**3/3** Django 测试通过 + **4/4** 定向 Node 契约断言通过（对照其父提交 `fe6e8f99` 在该两项 team 用例上为 `0/2` 失败）。 |
| **剩余风险与未验证边界** | 仍余 5 项遗留政策假设待拍板（见第 4 节）；未涵盖 MySQL 锁/并发、Redis/容器全量套件、远端 GitHub Actions。 |
| **Owner 合入门禁** | 已与前端 `f13bd87c` 通过合流预演检查点 `msg_589c7af1548d` §B；后续须待 `a3cbeb7d` 与前端新切片完成 QA 后重跑合流预演并获 Owner 审批。 |

#### Backend-8（Done+QA）：MySQL 测试夹具可重复性修复（`a3cbeb7d`）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-mysql-fixtures @ a3cbeb7df46fe5ff7558e031ff31a2a91f4b6ffd` |
| **父提交（Base SHA）** | `45fad9051d9cb0d79db5b05cf1fb1e1b96adc4f9`（`Ryuchen/xa-52-contract-fixtures`） |
| **独立 QA 回执** | **PASS** — `msg_8990735a7967`（`#52 e657`，`/tmp/xa-52-fixture-qa.StVThzT1/`） |
| **变更内容** | 合计改动 **2 个测试文件**（`+96/-26`）：<br>1. `site_messages/test_manual_push_recovery.py`：注入确定性 `id=90003`，同时保留真实 `stage_campaign` + `assertTrue(created)` + replay 校验；<br>2. `orders/tests/test_report_settlement_concurrency.py`：使用真实合成结账/履约/报单接口 + `settlement_time` / `mysql_settlement_time`。 |
| **独立 QA 验证结果** | - 临时隔离 `/tmp` MySQL 8.0.46：**9/9 PASS**（对比父提交 `45fad905` 同环境 **6/9，3/9 FAIL**）；<br>- SQLite：双端均 **7 OK + 2 skipped**；<br>- 实库观察：真实线程 `SELECT ... FOR UPDATE`、同 ID `90003` 跨店隔离及 `+73h` 时钟结算均被实测验证。 |
| **未验证与独立记录边界** | 1. exact 端口 `13306` 未由独立 QA 复用验证（为保持 Workplace 只读隔离）；<br>2. 未触碰的 `deploy/local-validation.sh:67-70` Compose 配置（`XA_TEST_MYSQL_USER=xa_verify` vs `common/mysql_test_support.py:23-26` `xa_test*` 守卫错配）另行保留待处理；<br>3. 未观察到另一种混合并发结算交错路径（即结算线程启动时订单已被另一并发请求先行结清的场景）。 |

#### Backend-9（Done+QA）：ASGI 聊天网络测试驱动收口（`a1f288b8`）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-redis-chat-driver @ a1f288b88fa3d206652a1629e050da55580138ba`（当前已通过独立 QA 的后端末端） |
| **父提交（Base SHA）** | `a3cbeb7df46fe5ff7558e031ff31a2a91f4b6ffd`（`Ryuchen/xa-52-mysql-fixtures`） |
| **独立 QA 回执** | **PASS** — `msg_9861a972e804`（`#52 e738`） |
| **变更内容** | **单文件纯测试 diff**：仅改动 `scripts/asgi-chat-network.cjs`（`+108/-22`），**零生产代码、零数据库迁移、零前端改动**，按认领所有权（reception ownership）更新 ASGI 跨进程聊天网络驱动测试。 |
| **独立 QA 验证结果** | - **真实跨进程组网**：在文件型 SQLite（`config.asgi_network_test_settings`，执行全部 **827** 个迁移）+ 本地真实 **Redis 8.12.2** + **两个真实 Daphne 4.2.3 进程**下实测：<br>  - **父提交对照 `a3cbeb7d`**：**0/1 预期基线失败**（未认领的 actor 1 收到了不带 `last_message` 的 `chat_session_update`，且 `can_read=false`、`claim_version=0`）；<br>  - **候选提交 `a1f288b8`**：**1/1 PASS**——覆盖真实认领（claim）与两次转单（transfer）API、**9 次 HTTP 403**、消息脱敏（redaction）、**2 次 HTTP 404** 吊销旧图片 URL、无关账号与无 `chat:view` 账号隔离排除、未读失效通知（unread invalidations）、老板重连 HTTP 历史恢复以及按账号区分的私有图片 URL；<br>- **语法与单元测试**：`node --check` 退出码 `0`；`chat.test_reception` **7/7 PASS**。 |
| **显式未验证边界** | **WSL / Docker 容器启动器（container launcher）在 macOS 本地显式标注为 UNVERIFIED**（本地无 `wsl.exe`）；合流与跨端联测须在后续合流验证中与最新前端末端一并覆盖。 |

---

### 3.2 前端候选谱系（Frontend Candidate Lineage）

#### Frontend-1：Slice 2 — `fronted/shared` 纳入 TypeScript 与 ESLint 基线覆盖

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice2-shared @ 3d5d0018d7fb1cb7b0ca2f158a674f35331569b4` |
| **父提交（Base SHA）** | `4265b51d70071344ae4feedaca34358d5f1d9bbe`（`Ryuchen/xa-52-inventory`） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更、调用方迁移与删减** | 合计改动 **11 个文件**（`+93/-28`）：<br>1. 为 `fronted/shared` 补齐 `tsconfig.json`、`eslint.config.js` 与 `typecheck` 脚本；<br>2. 将 `'shared'` 纳入 `fronted/eslint-baseline.mjs` 与 `fronted/eslint-baseline.json` 基线覆盖范围；<br>3. 将 `shared` 内的 `no-explicit-any` 存量从 **20 收紧至 4**。 |
| **备选方案与取舍** | 备选方案为一次性清零全仓 `shared` 与三端全部 700+ 条 ESLint 存量问题；但一次性清零会跨端大面积触碰业务文件并混合大量异步行为改动。先补齐 `shared` 工具链盲区并将棘轮接入 `eslint-baseline`，保证后续切片可受控收敛。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_0ed5818cae3a`，日志 `/tmp/xa-52-slice2-qa.BlORfFPd`）：<br>- Typecheck：**4/4**（`admin`/`boss`/`provider`/`shared`）全部通过；<br>- ESLint：**702/704**（`admin`/`boss`/`provider` 存量未放松，基线严格受控）；<br>- 前端单测：**532/532** 通过；<br>- 构建：**3/3** 应用构建通过。 |
| **剩余风险与未验证边界** | **Node 22 CI 环境与真实浏览器运行尚未验证**；`shared` 仍留有 4 处受控 `any` 基线及三端存量 `no-floating-promises`。 |
| **Owner 合入门禁** | 需与后续前端切片一起通过合并后浏览器/CI 复核，并由 Owner 批准合流与推送。 |

#### Frontend-2：Slice 3 — 8 个同构 UI 基础组件收敛至 `fronted/shared/src/ui/`

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice3-ui-dedup @ 3be85ff66c6bf65021ab26c2328f12126c0156d0` |
| **父提交（Base SHA）** | `3d5d0018d7fb1cb7b0ca2f158a674f35331569b4`（`Ryuchen/xa-52-slice2-shared`） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更、调用方迁移与删减** | 合计改动 **86 个文件**（`+201/-883`，实测净减 **-682 LOC**）：<br>1. 将三端 SHA-256 逐字节相同的 **8 个 UI 基础组件**（`avatar`、`card`、`dialog-layout`、`label`、`progress`、`scroll-area`、`separator`、`skeleton`）迁入 `fronted/shared/src/ui/`；<br>2. **删除三端 24 个重复副本文件**；<br>3. 迁移 **56 个调用方文件**改从共享入口导入；<br>4. 在 `fronted/admin/src/index.css` 补充 `@source ../../shared/src`，确保 Tailwind 扫描共享组件类名；<br>5. 在 `fronted/shared/tests/ui-dedup.test.ts` 新增 **4 项去重防回归守卫**；<br>6. 同步收紧 ESLint 基线 **704 → 702**。 |
| **备选方案与取舍** | 备选方案为连同 `boss`/`provider` 间同构但与 `admin` 密度不同的其余 14 个 UI 组件一并迁入 `shared`；但 Batch 1 已判定 `admin` 桌面密度属真实差异，且 `boss`/`provider` 是否长期同源待产品确认（归 D-08）。先收口 100% 字节同构的 8 个组件最安全（详见 [ADR 0001 §决策(d)](adr/0001-governance-guardrails-and-dual-lineage.md)）。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_fb68563a3f67`，日志 `/tmp/xa-52-slice3-qa.nGRQvqdF`）：<br>- Typecheck：**4/4** 通过；<br>- ESLint：**702/702** 通过；<br>- 前端单测：**536/536** 通过（含新增 4 项 `ui-dedup` 守卫）；<br>- 构建：**3/3** 应用构建通过，且对三端构建产物 CSS 校验 **121/121 Tailwind utilities 全部存在**。 |
| **剩余风险与未验证边界** | **真实浏览器交互渲染与 Node 22 CI 环境尚未验证**；其余 14 个 C 端共享 UI 组件留待 D-08 拍板。 |
| **Owner 合入门禁** | 需待前端谱系收尾及浏览器端到端冒烟/Node 22 CI 验证后，经 Owner 审批合入。 |

#### Frontend-3：Slice 4+5(FE) — `admin` 核心类型收紧、`@xa/money` 常量与单实例客户端

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `3e8f640ef642261f2564e2b57c1cec94a96297a4` |
| **父提交（Base SHA）** | `3be85ff66c6bf65021ab26c2328f12126c0156d0`（`Ryuchen/xa-52-slice3-ui-dedup`） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更、调用方迁移与删减** | 合计改动 **46 个文件**（`+292/-178`）：<br>1. **Slice 4**：收紧 `fronted/admin/src/lib/auth.ts`、`format.ts`、`api/request.ts` 的 `any` 逃逸；<br>2. **Slice 5(FE)**：将 `LEGACY_AMOUNT_LIMIT` 统一收敛至 `@xa/money`（附 8 项边界校验），并将 `boss`（`4→1`）与 `provider`（`3→1`）内的多点 `createApiClient` 实例化收敛为单端单实例（附单实例守卫测试）。 |
| **备选方案与取舍** | 备选方案为同步强改全仓 `admin` 其余 118 处 `any` 与 6 处专用原生 `fetch()`（如 CSV 导出流与签名媒体）；但专用流/域隔离属真实差异，一次性清零全仓 `any` 改动面过大。先切断核心 `auth`/`format`/`request` 传染源与客户端多实例分散最稳妥。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_9e7f08cc6e98`，日志 `/tmp/xa-52-slice45fe-qa.tp45gyvt`）：<br>- Typecheck：**4/4** 通过；<br>- ESLint 基线收紧 **702 → 692**（其中 `admin` `no-explicit-any` **128 → 118**）；<br>- 前端单测：**539/539** 通过（含 `boss` `4→1` 与 `provider` `3→1` 单例守卫、`LEGACY_AMOUNT_LIMIT` 与 8 项边界校验）；<br>- 构建：**3/3** 应用构建通过。 |
| **剩余风险与未验证边界** | **真实浏览器与 Node 22 CI 尚未验证**；`admin` 仍余 `118` 处 `no-explicit-any` 与待清理的 `no-floating-promises`。 |
| **Owner 合入门禁** | 需与后续 `Slice 7` / `Slice 10` 及合流预演一并复核，由 Owner 批准合入。 |

#### Frontend-4：Slice 7 — `boss`/`provider` 双份加购退款范围与提议组件收敛

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `xa-52-slice7-addon-refund @ 33f7f59bda7f6169ea58106a7485c0c367c8b8c2`（基于初版 `820eaf88` 跟进收口完成） |
| **父提交（Base SHA）** | `3e8f640ef642261f2564e2b57c1cec94a96297a4`（Slice 4+5(FE)） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 相比基线累计净减 **-566 LOC**：<br>1. 正式退役被替代的 `fronted/shared/src/addon-refund-decision.ts`；<br>2. 将 **12 条**原 `addon-refund-decision.test.ts` 测试迁移至权威实现 `addon-refund-scope.ts` 并附删除防回退守卫；<br>3. ESLint 基线由 `692` 压至 `662`。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_6941b929d6bb`，日志 `/tmp/xa-52-slice7-qa.guMMWJf0`）：<br>- Typecheck：**4/4** 通过；<br>- ESLint：**662/662** 通过（`692 → 662`）；<br>- 前端单测：**543/543** 通过（其中 **87/87** 定向测试含 `12` 条迁移用例 + `60` 项范围测试 + `15` 项组件测试）；<br>- 构建：**3/3** 应用构建通过；<br>- 角色差分校验：**12/12** 场景（`6 boss + 6 provider`）与原实现输出一致，且确认 `addon-refund-decision.ts` 退役并受删除守卫保护。 |
| **剩余风险与未验证边界** | **真实浏览器与 Node 22 CI 尚未验证**。 |
| **Owner 合入门禁** | 已随前端完整谱系 `aa6548a4` 通过独立 QA 及一次性导出合流预演，待 Owner 审批合并与推送。 |

#### Frontend-5：Slice 10A — `boss` + `provider` `no-floating-promises` 清零

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `aa6548a48931aaf4731a552bb98bf8f50a2ab753` |
| **父提交（Base SHA）** | `33f7f59bda7f6169ea58106a7485c0c367c8b8c2`（Slice 7） |
| **当前状态** | `Done+QA`（独立 QA PASS；中期合流检查点前端锚点） |
| **变更与收敛范围** | 合计改动 **11 个文件**（`+27/-29`）：`boss` 存量 `no-floating-promises` **23 → 0**、`provider` **4 → 0**，ESLint 基线 **662 → 635**，**0 处新增 `eslint-disable`**。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_fe3c394f1934` Section A，日志 `/tmp/xa-52-slice10-qa.zpKxxBir`）：`4/4` typecheck、`635/635` lint、`543/543` 单测、`3/3` 构建通过；浏览器与 Node 22 CI 未验。 |

#### Frontend-6：Slice 9 — 订单状态单一权威收口至 `shared/order-lifecycle.ts`

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `4fca868a70719d66f502928c5a1a5c94d84a788f` |
| **父提交（Base SHA）** | `aa6548a48931aaf4731a552bb98bf8f50a2ab753`（Slice 10A） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 合计改动 **18 个文件**（`+664/-112`）：将分散于多端的订单状态字典与标签映射收敛至 `fronted/shared/src/order-lifecycle.ts` 权威模块。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_1f25a38c7c10`）：全端 **558/558** 前端单测及 typecheck/lint/build 通过；真实浏览器与 Node 22 CI 未验。 |

#### Frontend-7：Slice 11A — 拆分 `admin/src/pages/Support.tsx`

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `8118b2502c76f10c8c62dde1856975ac91ae7b02` |
| **父提交（Base SHA）** | `4fca868a70719d66f502928c5a1a5c94d84a788f`（Slice 9） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 将 `Support.tsx` 从 **2,021L 拆瘦为 5L** 入口壳，拆出 **9 个子模块**并新增 **82L 结构防回退守卫**。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_85265e9673aa`，日志 `/tmp/xa-52-slice11a-qa.UDmAoWa4`）：**561/561** 前端单测及 typecheck/lint/build 通过；真实浏览器与 Node 22 CI 未验。 |

#### Frontend-8：Slice 10B — `admin` `no-floating-promises` 全量清零（全仓前端清零）

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `7bf4a523c405bb1cc1fa27adc6edb51ad9f34897` |
| **父提交（Base SHA）** | `8118b2502c76f10c8c62dde1856975ac91ae7b02`（Slice 11A） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 将 `admin` 存量 `no-floating-promises` 从 **237 → 0**（含 **9 处生产代码 + 228 处测试代码**），至此**全仓前端 `no-floating-promises` = 0**，ESLint 总基线由 **635 压降至 398**。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_919cd0bc31e3`，日志 `/tmp/xa-52-slice10b-qa.31Vbq6It`）：ESLint `398/398`、**561/561** 单测及 typecheck/build 通过；真实浏览器与 Node 22 CI 未验。 |

#### Frontend-9：Slice 11B — 拆分 `admin/src/pages/Financials.tsx`

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `b959df060accdf01f56c470d7f119a8b0c0e0e72` |
| **父提交（Base SHA）** | `7bf4a523c405bb1cc1fa27adc6edb51ad9f34897`（Slice 10B） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 将 `Financials.tsx` 从 **1,834L 拆瘦为 7L** 入口壳，拆出 **13 个子模块**并新增 **176L 结构防回退守卫**。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_9f5538e9c680`）：**565/565** 前端单测通过、**398/398** ESLint 通过、typecheck/build 通过；真实浏览器与 Node 22 CI 未验。 |

#### Frontend-10：`loading-lifecycle` — `useLoad` 自稳态修复

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-loading-lifecycle @ f13bd87c01671bace4ee77ab0d09b832100b9662` |
| **父提交（Base SHA）** | `b959df060accdf01f56c470d7f119a8b0c0e0e72`（Slice 11B） |
| **当前状态** | `Done+QA`（独立 QA PASS；[ADR 0002](adr/0002-frontend-loading-lifecycle-ownership.md) · 已与后端 `45fad905` 执行合流预演 `msg_589c7af1548d` §B） |
| **变更与收敛范围** | 合计改动 **6 个文件**（`+1594/-62`）：在 `admin/src/components/business.tsx` 与 `boss/src/business/ui.tsx` 的 `useLoad` 内实现自稳态生命周期所有权（effect-committed ref sync + 世代计数与挂载守卫），修复 `boss` `reload()` 漏掉 `setVersion`、在 `OrdersPage` 对 `visible` 派生物执行 memo 稳定化，并新增 **7 项**跨端生命周期测试。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_589c7af1548d` Section A）：**7/7** 生命周期测试、**572/572** 单测、**398/398** ESLint、**4/4** typecheck、**3/3** 构建通过；真实浏览器 E2E 与 Node 22 CI 未验。 |

#### Frontend-11：Slice 11C — 拆分 `admin/src/pages/Orders.tsx`

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice11c-admin-orders @ 7abe1201857b7c4d00829aac2d99ee24b74f48d2` |
| **父提交（Base SHA）** | `f13bd87c01671bace4ee77ab0d09b832100b9662`（`loading-lifecycle`） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 合计改动 **19 个文件**（`+3757/-1862`）：将 `admin/src/pages/Orders.tsx` 从 **1,861L 拆瘦为 3L** 入口壳，拆出 **16 个领域子模块（均 <= 386L）** + **6 项守卫**；ESLint 基线收紧 **398 → 396**（其中 `admin` `no-explicit-any` **118 → 116**）。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_2a737794dbf0`）：**4/4** typecheck、**396/396** ESLint、**578/578** 单测、**3/3** 构建通过；导出/权威/状态日志及 AST API 跨 **14 次 `request` + 4 次 `reviewedFundRequest`** 调用实现 **100% 等价**。 |
| **剩余风险与未验证边界** | `admin/Orders.tsx` 状态日志 `enumLabel` 文案复核列入延后/待确认项；真实浏览器与 Node 22 CI 未验；尚未纳入此前 `45fad905 + f13bd87c` 合流预演。 |

#### Frontend-12：Slice 11D — 拆分 `provider/src/pages/Orders.tsx`

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice11d-provider-orders @ 11b2ed8f4d00a79b95f4ffd8572640eb37d45d0e`（基于 `7abe1201` 共 2 次提交：`5bd8b7ab` + `11b2ed8f` 修复文件尾空行） |
| **父提交（Base SHA）** | `7abe1201857b7c4d00829aac2d99ee24b74f48d2`（Slice 11C） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 合计改动 **17 个文件**（`+4328/-2693`）：将 `provider/src/pages/Orders.tsx` 从 **2,693L 拆瘦为 7L** 入口壳，拆出 **15 个子模块** + **5 项守卫**。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_ad38ba07ee0e`，日志 `/tmp/xa-52-provider-orders.idgeadyO/`）：<br>- 静态与单测：**4/4** typecheck、**396/396** lint、**583/583** 单测、**3/3** 构建通过；<br>- API 与契约：**20/20** API 调用等价，与后端 `45fad905` 配对通过 **9/9 Django 夹具 + 14 项 Node 契约**；<br>- 真实 Chrome 158 复核：**4/4** 用例通过，**29/29** 条 GET 请求完全一致且 **0 次浏览器写操作**。 |
| **剩余风险与未验证边界** | Node 22 CI 与完整全仓合流预演尚待后续统一重跑。 |

#### Frontend-13：管理端派单计数生命周期修复（`b99a2760`）与最小收窄决策（`#52 e647`）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-admin-dispatch-notice @ b99a2760516a5e6159fa257dec0f293ebf698e3c` |
| **父提交（Base SHA）** | `11b2ed8f4d00a79b95f4ffd8572640eb37d45d0e`（Slice 11D） |
| **当前状态** | `Done+QA`（独立 QA + 真机 Chrome/Django 对照 PASS · 详见 [ADR 0003](adr/0003-admin-dispatch-narrowing-and-runtime-cycles.md)） |
| **变更内容** | 合计改动 **3 个文件**（`+1129/-57`）：`Notifications.tsx`、`lib/auth.ts`、`dispatch-notice-lifecycle.test.ts`。 |
| **验证与对照实证** | 独立 QA + 真机 Chrome/Django 对照 **PASS**（`msg_45138f16f33e`，日志 `/tmp/xa-52-dispatch-qa.KhL00GPQ/`，`#52 e647`）：<br>- 父提交 `11b2ed8f` 启动期发起 **2,792** 次、空闲期发起 **6,099** 次计数 GET（原生 WS 对照组 `2,479 + 5,785`）；<br>- `b99a2760` 与临时仅改 `Notifications.tsx` 收窄变体均降至 **1 次启动 + 0 次空闲** 计数 GET，且在 `shenglang` 与 `xinan` 双店通过 **9/9** Chrome/Django 用例、产出 **89/89** 条一致 HTTP 记录；<br>- 核查 **43 个生产文件**内 **74 处** `useAdminAuth()` 调用方：**0 处**依赖 `auth` 引用相等，因此决定在独立切片中采纳更窄的「仅 `Notifications.tsx`」方案。 |

#### Frontend-14（Done+QA）：Boss 结账运行时循环消除（`d2d13c81`）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-boss-checkout-cycle @ d2d13c81ce2204ef4de95180a375a22398c9a741`（基于 `b99a2760` 共 2 次提交：`ef999a0c` + `d2d13c81` 单向守卫精炼） |
| **父提交（Base SHA）** | `b99a2760516a5e6159fa257dec0f293ebf698e3c`（`b99a2760`） |
| **独立 QA 回执** | **PASS** — `msg_9160e94eeb1e`（`#52 e656`，`/tmp/xa-52-checkout-cycle-qa.CjzySeOz/`） |
| **变更与非运行时环台账** | 合计改动 **3 个文件**（`+719/-3`）：`boss/src/App.tsx`、`boss/src/business/commerce.tsx`、`shared/tests/runtime-dependency-cycles.test.ts`。<br>*依赖台账精准标注*：`admin` 内保留未改的 2 处循环（`SearchableSelect/business` 与 `PlatformPassRepaymentActions/PlatformPassRepaymentRead`）属于 **type-only-return（仅类型返回）非运行时环**，单独评估、**不标记为运行时循环**。 |
| **独立 QA 验证与守卫边界** | 扫描 **343 个文件 / 1,583 条静态运行时边**，**0 运行时 SCC 环**；变更植入（mutation）破坏证明通过；真实 Chrome 158 + Django `45fad905` 报价（quote）与解析（resolve）冒烟 PASS（0 次浏览器创建写入）。<br>*历史局限与 `27072a2d` 取代说明*：**仅限静态依赖边**属于 **`d2d13c81` 当时的历史检验结果**（当时对 3 处字面量 `import()` 仅作单独扫描确认 0 循环，未来动态环不在该静态守卫内）；**该局限已于 `27072a2d` 明确被取代（superseded）**——据 `msg_f29bc09e9377`，借助共享 `ts-module-graph.ts`，**页面边界守卫与工作区依赖守卫现双双拦截由可解析字符串字面量 `import()` 调用引入的运行时循环**，目前**仅计算型 / 非字面量动态 `import(expr)`** 仍处于静态图解析范围之外。 |

#### Frontend-15（Done+QA）：管理端 `Notifications.tsx` 最小收窄（`4309c3b8`）

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `4309c3b81130e0f21357ae1099774909555e17f2`（[ADR 0003](adr/0003-admin-dispatch-narrowing-and-runtime-cycles.md)） |
| **父提交（Base SHA）** | `d2d13c81ce2204ef4de95180a375a22398c9a741`（`d2d13c81`） |
| **独立 QA 回执** | **PASS** — `msg_c5f3758a612c`（`#52 e657`，`/tmp/xa-52-narrow-qa.FHsHZtDQ/`） |
| **变更与验证结果** | `admin/src/lib/auth.ts` 与 `11b2ed8f` 字节一致；`admin/src/components/Notifications.tsx` 与浏览器实测通过的 `b99a2760` 字节一致；移除 `dispatch-notice-lifecycle.test.ts` 中 2 条 auth 引用相等性断言并保留全部 6/6 行为生命周期检查。<br>QA 实测：**4/4** typecheck、**396/396** lint、**592/592** 单测（含 6/6 dispatch 行为检查）、**3/3** 构建均 PASS。 |

#### Frontend-16（Done+QA）：稳定路由边界页面守卫精炼（`27072a2d`）

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `27072a2d76796d153b72f53c819a7d76fceb1638` |
| **父提交（Base SHA）** | `4309c3b81130e0f21357ae1099774909555e17f2`（`4309c3b8`） |
| **独立 QA 回执** | **PASS** — `msg_f29bc09e9377`（`/tmp/xa-52-page-boundary-qa.3Ul92giE/`）；并于 `#52 e686` 核实 `People`/`Operations`/`Catalog` 精确公开导出边界（见 [03-remaining-scope-and-combined-validation-plan.md](03-remaining-scope-and-combined-validation-plan.md) 第 3 节） |
| **变更内容** | 仅改动 **8 个测试文件**（`+1260/-631`），**零生产代码、零依赖、零 ESLint 基线变更**；抽取共享 TS AST 模块图引擎 `ts-module-graph.ts` 并与 `runtime-dependency-cycles.test.ts` 协同，以路由门面 / 公共导出 / 依赖边界守卫替代 admin Support/Financials/Orders 与 provider Orders 测试中脆性的 `readdirSync`/`deepEqual` 私有文件清单断言。 |
| **独立 QA 实测结果** | - **全量门禁**：**4/4** typecheck、**396/396** lint、**597/597** 单测、**3/3** 构建均 PASS；<br>- **行为等价**：全部 **14 项**既有非结构测试及 **143 条**断言逐字节一致；<br>- **双向变异证明**：正向变异（嵌套私有 `.ts`/`.tsx` 辅助模块）**6/6** 通过；**6 项**负向变异全部拒止（包含门面膨胀、缺失导出、直接静态/动态私有导入、静态运行时循环，以及**通过可解析字符串字面量 `import()` 形成的运行时循环——页面边界与工作区依赖两类守卫现已双双拒止**，仅计算型/非字面量动态 `import(expr)` 留在静态图之外）。 |

#### Frontend-17（Done+QA）：仅测试 DOM-Fixture 去重（`9dfa869e`）

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `9dfa869e225db85c0a7c881eee72a456bb129775` |
| **父提交（Base SHA）** | `27072a2d76796d153b72f53c819a7d76fceb1638`（`27072a2d`） |
| **独立 QA 回执** | **PASS** — `msg_464941b8ed17`（`/tmp/xa-52-dom-fixture-qa.QYFrex3r/`） |
| **变更与迁移范围** | 仅改动 **6 个测试文件**（`+896/-1,246`，整体净减 **-350 LOC**；4 套被迁移测试共净减 **-1,104 LOC**），**零生产代码、零依赖、零 ESLint 基线变更**：<br>1. 抽取共享 `dom-fixture.ts` 并附带 **3 项回滚测试**（普通恢复、多根抛出清理续行及首错原样抛出保持、不可配置 `Infinity` 属性安装回滚 + QA 独立 3-root 双抛探针）；<br>2. 在 `dispatch-notice-lifecycle.test.ts` 退役未使用的 `authSnapshots`/`authMod` 探针，同时保留全部 **6 条**行为测试体逐字节一致。 |
| **刻意保留独立的第 5 份套组** | **`fronted/boss/tests/addon-refund-proposals.test.ts`（逐字节一致、明确保留独立不合入 `dom-fixture.ts`）**——因为其不能在不引入额外模拟层或断言回归风险的前提下与 `dom-fixture.ts` 合一：<br>- 设置 `DomDocument.hidden = true`（`dom-fixture.ts` 为 `false`）；<br>- `DomComment.textContent` 返回 `this.data`（`dom-fixture.ts` 为 `""`）；<br>- `preventDefault()` 按 `cancelable` 门控且 `stopPropagation()` 清空 `bubbles`；<br>- 无条件覆写 `event.target`；<br>- 新增 `DomNode` 遍历/重挂接（`firstChild`、`lastChild`、`nextSibling`、`parentElement`、`contains`、`getRootNode`）及 `DomElement` 表单/命名空间/焦点 API（`localName`、`namespaceURI`、`checked`、`value`、`type`、`children`、`style.setProperty`、`setAttributeNS`、`removeAttributeNS`、`focus`、`blur`）；<br>- 在 `renderToStaticMarkup`/`createRoot` 之前直接安装全局对象且不做 teardown。 |
| **独立 QA 实测结果** | **4/4** typecheck、**396/396** lint、**600/600** 单测、**3/3** 构建全部 PASS。 |

#### Frontend-18（Done+QA）：People `CashDepositTopup` 弹窗连线修复（`7ca00d05`）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-people-deposit-dialog @ 7ca00d05c95a6da224590df490452806dc01682e` |
| **父提交（Base SHA）** | `9dfa869e225db85c0a7c881eee72a456bb129775`（`9dfa869e`） |
| **独立 QA 回执** | **PASS** — `msg_2491e6797f81`（`#52 e723`） |
| **变更与迁移范围** | 合计改动 **2 个文件**（`+528/-3`），**零后端/迁移/ESLint 基线扩张**：<br>1. `fronted/admin/src/pages/People.tsx`（`+7/-3`，SHA-256 `ea480f65261400e6d37630e4a6faba6d60e90811bb22a47f955fb481058c5c01`）：依据 `#52 e666` 失效浏览器基线与 `#52 e684` `a3cbeb7d` API 契约基线，将 `CashDepositTopup` 弹窗接回 `EscortsPage` 下并退役不可达的 `UsersPage` 挂载点（与 `People.tsx` 大页拆分解耦独立交付）；<br>2. 新增 `fronted/admin/tests/people-deposit-dialog.test.ts`（`+521`）。 |
| **独立 QA 实测结果** | - **静态与单测**：**4/4** typecheck、**396** 基线 lint（`0` 新增、`0` `no-floating-promises`）、**604/604** 前端单测（含 **4/4** People 测试，且父提交 `9dfa869e` 负对照按预期失败）、**3/3** 构建均 PASS；<br>- **真实 Chrome / Django（基于后端 `a3cbeb7d`）**：<br>  1. **只读授权与隔离验证 PASS**：授权角色 **13 次 GET / 0 写操作**；只读（view-only）账号无弹窗入口且直接 GET 返回 **403**；<br>  2. **独立合成提交 / post-commit-503 恢复验证 PASS**：产生 **1 份回执**、**1 个请求键**、**1 笔 `DEPOSIT_INCOME`（1234 原始单位）**、**0 笔订单**。 |

#### Frontend-19（Done+QA）：P1 `People.tsx` 边界拆分（`271d2331`）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-p1-people @ 271d2331a71ab98329e211745944aef6940d6e7a` |
| **父提交（Base SHA）** | `7ca00d05c95a6da224590df490452806dc01682e`（`Ryuchen/xa-52-people-deposit-dialog`） |
| **独立 QA 回执** | **PASS** — `msg_f7e87769a9c4`；**另行绑定独立浏览器实证 `#52 e742`** |
| **变更与迁移范围** | 合计改动 **21 个文件**（`+4560/-3014`），**零后端/迁移改动**：<br>1. 将 `fronted/admin/src/pages/People.tsx` 从 **3,012 LOC 拆瘦为 4 LOC 薄入口导出壳**，拆出 **18 个私有子模块（均 `<= 384 LOC`）**；<br>2. ESLint 基线由 **396 压降至 393**；<br>3. 完整保留 `UsersPage` / `EscortsPage` / `RegistrationsPage` 公开导出边界、`Store-key` 回落（fallback）、活跃草稿隔离（active draft isolation）及 `7ca00d05` `CashDepositTopup` 弹窗行为，并接入共享 `page-boundary-helper` 守卫。 |
| **独立 QA 实测结果** | - **全量门禁**：**4/4** typecheck、**393/393** lint（`0` 新增、`0` `no-floating-promises`）、**609/609** 前端单测（含 **5/5** `people-decomposition` 与 **4/4** `people-deposit-dialog`）、**3/3** 构建均 PASS；<br>- **结构与状态守卫**：共享 `page-boundary-helper` 守卫、`UsersPage`/`EscortsPage`/`RegistrationsPage` 公开导出、`Store-key` 回落与活跃草稿隔离全部验证通过；<br>- **另行绑定浏览器实证**：**`#52 e742`**（与 `msg_f7e87769a9c4` 分开登记）。 |
| **显式未验证边界** | `msg_f7e87769a9c4` 本次独立 QA 仅执行单测与 DOM 套件，**该次 QA 运行内未单跑独立 Chrome/Django**（独立浏览器实证由另行绑定的 `#52 e742` 单独记账）；跨端合流已对应已结单检查点 `a1f288b8 + 271d2331`（`msg_5e06516a7c03` / `#52 e767`，原派单 `msg_a1935216a396`；独立预绑定补充见 `#52 e768`，详见第 5.1 节）。 |

#### Frontend-20（Done+QA）：P2 预拆分 `ClaimsPage` 筛选预填（`d09360eb`）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-p2-claims-prefill @ d09360ebab4e1ddc1c1de511e875a15bb8c43cc7` |
| **父提交（Base SHA）** | `271d2331a71ab98329e211745944aef6940d6e7a`（`Ryuchen/xa-52-p1-people`） |
| **独立 QA 回执** | **PASS** — **`msg_6dcfbe2df2a8` / `#52 e760`**（另附本地浏览器实证 **`#52 e753`**） |
| **变更与迁移范围** | 合计改动 **2 个文件**（`+339/-2`），**零后端/迁移/ESLint 基线扩张**：<br>1. `fronted/admin/src/pages/Operations.tsx`（`+2/-2`）：首轮加载应用初始筛选参数；<br>2. 新增 `fronted/admin/tests/operations-claims-prefill.test.ts`（`+337`）。 |
| **独立 QA 实测结果** | - **静态、构建与全量单测**：**`393`** lint、**`3/3`** 构建、**`614/614`** 前端单测全部 **PASS**；<br>- **父提交负对照**：未改父提交 `271d2331` 在 **`search=VIP`** 与 **`search=海洋搭子`** 上按预期 **`2/5` 失败**；<br>- **本地浏览器实证**：**`#52 e753`**（另行登记）。 |

#### Frontend-21（Done+QA）：P2 `Operations.tsx` 边界拆分（`0ff70ecd`）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-p2-operations @ 0ff70ecdb657e5de0a4b630cce544e057e7a70aa` |
| **父提交（Base SHA）** | `d09360ebab4e1ddc1c1de511e875a15bb8c43cc7`（`Ryuchen/xa-52-p2-claims-prefill`） |
| **独立 QA 回执** | **PASS** — **`msg_96b51fe64bff` / `#52 e783`**；**另附独立 Chrome/Django `25/25` 实证 `#52 e776`** |
| **变更与迁移范围** | 合计改动 **19 个文件**（`+5594/-3929`），**零后端/迁移改动**：<br>1. 将 `fronted/admin/src/pages/Operations.tsx` 从 **3,924 LOC 拆瘦为 3 LOC 桶入口（barrel）**，拆出 **16 个私有子模块（均 `<= 465 LOC`）**；<br>2. ESLint 基线由 **393 压降至 383**；<br>3. 完整保留 `#52 e686`/`e721`/`e722`（`ClubOperationsPage`/`OperationPage`/`CheckinPage` 与 14 个 `operationPages` 路由目标）、`d09360eb` `ClaimsPage` 预填行为、直接 API/列表/审核调用签名，并覆盖 **`#52 e752`**（路由/权限外壳、`ClaimsPage` 查询/详情/草稿、process 上的 `expected_details`/`expected_status`/`expected_terms` 与 tag 动作上的 `expected_tag`〔`Operations` 无 `expected_version` 字段〕、3 处 `MutationInline` 调用方）与 **`#52 e755`**（P2 草稿持久化）；<br>4. **原样保留既有缺陷**：`#operation-birthday` 草稿既有缺陷（**`#52 e769`**）在 P2 中保持未改，交由紧接其后的窄修处理。 |
| **独立 QA 与实证结果** | - **离线仓内门禁（`msg_96b51fe64bff` / `#52 e783`）**：**`4/4`** typecheck、**`383`** lint、**`619/619`** 前端单测、**`3/3`** 应用构建全部 **PASS**；<br>- **独立 Chrome/Django 实证（`#52 e776`）**：在精确 **`0ff70ecd + a1f288b8`** 上重放 **`25/25`** 项 Chrome/Django 用例，**`0` 写操作**且**快照一致**，完整保留公开导出与直接 API/列表/审核调用签名；<br>- **分离记账边界**：`#52 e752` 所附受限后端预绑定监听与过期状态 `409` 详情观察继续独立于合流门禁与浏览器基线保留。 |

#### Frontend-22（Done+QA）：成员设置 `#operation-birthday` 草稿窄修（`0605aa5d`）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-member-settings-draft @ 0605aa5d34fd0d66257105c837acfe1d88daf6c2`（**当前已通过独立 QA 的前端末端**） |
| **父提交（Base SHA）** | `0ff70ecdb657e5de0a4b630cce544e057e7a70aa`（`Ryuchen/xa-52-p2-operations`） |
| **独立 QA 回执** | **PASS** — **`msg_9799f5ff0603`**（**仅离线 DOM/Mock API 测试套**；Chrome/Django 实证另记于 **`#52 e770` / `#52 e780`**） |
| **变更与迁移范围** | 合计改动 **2 个文件**（`+262/-15`），**零重复测试文件（zero duplicate test file）**、**零后端/迁移/ESLint 基线扩张**：<br>1. `OperationConfigPage.tsx`（`+20/-11`）：修复 `0ff70ecd` 原样保留的既有 `#operation-birthday` 草稿缺陷（`#52 e769`）；<br>2. `operations-decomposition.test.ts`（`+242/-4`）：补充成员设置草稿行为矩阵校验。 |
| **独立 QA 实测结果（`msg_9799f5ff0603`）** | - **静态、构建与全量单测**：**`4/4`** typecheck、**`383`** lint（`0` 新增、`0` `no-floating-promises`）、**`622/622`** 前端单测（含 **`8/8`** `operations-decomposition`）、**`3/3`** 应用构建全部 **PASS**；<br>- **覆盖行为矩阵**：`#operation-birthday` 编辑/保存 **`2 -> 3`**（8 字段 `PUT` 载荷保持不变）、零写入重置 **`6/S2 -> 2/S1`**、提交后 **`503`** 草稿与锁定保留、失败重读保留、成功重读采纳快照 **`4`** 并保留共享待审区、显式 **`核对后解除`** 解锁且 `PUT` 计数=**`1`**；<br>- **父提交负对照**：未改父提交 `0ff70ecd` 在 `#operation-birthday` 上按预期 **`4/8`** 失败。 |
| **显式未验证与合流派单状态** | `msg_9799f5ff0603` **仅为离线 DOM/Mock API 测试套**，真实 Chrome/Django 实证单独记录于 **`#52 e770` / `#52 e780`**；`a1f288b8 + 0605aa5d`（基于 `4265b51d`）已收精确合流终审回执 **`msg_7843b466d9ec` / `#52 e843`**（Assembly/static/targeted BE/FE/contracts ALL PASS；preserves raw strict-offline full SQLite gate FAIL）。前端末端已推进至 **`185db504`**（P4 Boss community decomposition `5027cf43` QA PASS via `msg_8c8de7366d1a` + CheckinPage reload recovery narrow fix `185db504` QA PASS via `msg_77bc24115129`），最终合流 QA settled verdict for `a1f288b8 + 185db504` on `4265b51d`: **`msg_c0ce3d80f788` / `#52 e962`**。 |

#### Frontend-23（Done+QA）：P3 `Catalog.tsx` 保持行为不变拆分（`3e696363`）与玩法筛选修复（`579dee96`），以及 Boss lottery class-token markup fix（`8c30c0b3`）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-p3-catalog @ 3e696363`（已验前端末端 · 14 LOC barrel + 22 submodules ≤ 4706L → 14L，631/631 tests）、`Ryuchen/xa-52-gameplay-filter @ 579dee96`（2 files `+253/-13`, 632/632 tests）、`Ryuchen/xa-52-boss-lottery-fix @ 8c30c0b3`（2 files `+597/-2` at community.tsx lines 1697 & 1861, 637/637 tests） |
| **独立 QA 回执** | **PASS** — **`msg_62e341b64e45` + `#52 e814` replay**（P3 Catalog decomposition）、**`msg_1745b7fd72ef` + `#52 e820/e824`**（gameplay filter fix，parent negative control 2/10 expected failures）、**`msg_1c83e706a7ab` + `#52 e836/e842`**（Boss lottery class-token markup fix，parent negative control 4/5 expected failures） |
| **变更与迁移范围** | P3 Catalog：将 `fronted/admin/src/pages/Catalog.tsx` 从 **4,706L** 拆瘦为 **14L barrel** + 22 个子模块；ESLint baseline 维持 **383**。Gameplay filter fix：修复 `/promotions` 页面玩法筛选选中遮蔽缺陷。Boss lottery fix：将 Boss community.tsx 中硬编码的十连抽类 token（class-token）改为动态生成。 |

---

## 4. 前端契约覆盖清单（28/33 已覆盖 vs 5 项遗留政策假设）

在后端夹具补齐提交 `fe6e8f99`、`45fad905` 及专项契约验证完成后，`scripts/fronted-*-contracts.test.mjs` 的 **33 项**契约用例实测盘点如下：

| 类别 | 数量 | 覆盖 / 阻塞明细与证据 |
| --- | --- | --- |
| **已实库夹具验证覆盖** | **28 / 33** | 1. **初始实测覆盖（25/33）**：`msg_ff260b9bfb94`（日志 `/tmp/xa-52-contract-qa.2S92PA64`）；<br>2. **补齐转单订单夹具（+1 → 26/33）**：`XA_TRANSFERRED_ORDER_JSON`（`fe6e8f99`，独立 QA PASS `msg_7d5571040447`）；<br>3. **补齐团队申请/详情失效响应夹具（+2 → 28/33）**：`XA_TEAM_APPLICATION_LOST_HTTP` 与 `XA_TEAM_DETAIL_LOST_HTTP`（`45fad905`，独立 QA PASS `msg_970bf03364f8`）。 |
| **剩余遗留政策假设（延后）** | **5 / 33** | **以下 5 项均属旧业务口径/生产策略假设，需产品或业务政策拍板（而非单纯测试夹具问题），不在本轮治理内强改**：<br>1. **3 项旧即时抢单 503 假设**：`XA_PROVIDER_GRAB_LOST_HTTP`、`XA_PROVIDER_STALE_GRAB_HTTP`、`XA_PROVIDER_FLOW_LOST_HTTP`；<br>2. **2 项旧钱包推广收益预期**：`XA_REAL_WALLET_JSON`、`XA_REAL_GIFT_BENEFITS`。 |

---

## 5. 合流预演实证、阶段附证与浏览器对比锚点（严格区分单分支 QA）

> [!IMPORTANT]
> 本节严格分列 **历史已结单合流回执 `a1f288b8 + 0605aa5d`（`msg_7843b466d9ec` / `#52 e843`，保留原始严格离线全量 SQLite 失败明细；已被 `a1f288b8 + 185db504` on `4265b51d` 的 `msg_c0ce3d80f788` / `#52 e962` 与 `msg_a05993953849` / `#52 e966` 取代为最终 settled verdict）**、**最新已结单合流回执 `a1f288b8 + 185db504`（`msg_c0ce3d80f788` / `#52 e962` + `msg_a05993953849` / `#52 e966`）**、**已结单合流回执 `a1f288b8 + 271d2331`（`msg_5e06516a7c03` / `#52 e767`，与 `#52 e768` 严格分列）**、**前轮已清洗合流回执 `a3cbeb7d + 7ca00d05`（`msg_ab8950b0be64` / `#52 e751`）**、**历史阶段性检查点** 与 **浏览器/局部/未来矩阵/临时实证**；严禁将单分支 QA、待最终回执派单或受限范围观测视作后续末端合流 PASS。

### 5.0 历史已结单合流检查点：`a1f288b8 + 0605aa5d`（`msg_7843b466d9ec` / `#52 e843`；已被 `a1f288b8 + 185db504` on `4265b51d` 的 `msg_c0ce3d80f788` / `#52 e962` 与 `msg_a05993953849` / `#52 e966` 取代为最终 settled verdict）

| 核查维度 | 最终实测结果与显式保留的失败/未验边界 |
| --- | --- |
| **合流锚点对与基线** | `BASE_SHA = 4265b51d70071344ae4feedaca34358d5f1d9bbe`；`BACKEND_TIP = a1f288b88fa3d206652a1629e050da55580138ba`（`Ryuchen/xa-52-redis-chat-driver`） + `FRONTEND_TIP = 0605aa5d34fd0d66257105c837acfe1d88daf6c2`（`Ryuchen/xa-52-member-settings-draft`）。 |
| **Assembly/static/targeted BE/FE/contracts (ALL PASS)** | Assembly/static/targeted BE (`128/130`, 2 MySQL skips)/FE (`622/622`, `383` lint, `3/3` builds)/frozen `28-of-33` contracts (`22/22` producers, `30` Node assertions) ALL PASS; `107 BE + 284 FE = 391` disjoint paths; `5,155` tracked files verified. |
| **显式保留的原始严格离线全量 SQLite 门禁 FAIL** | **`msg_5e06516a7c03`** 计数对比：`949->949` frozen, `0->0` non-frozen business failures, `89->89` sandbox LiveServer bind PermissionErrors, `165->165` unexecuted bodies UNVERIFIED；keep the **#52 e768 prebound supplement strictly separate**. |

### 5.1 已结单合流检查点：`a1f288b8 + 271d2331`（`msg_5e06516a7c03` / `#52 e767`）与独立预绑定补充（`#52 e768`）

| 核查维度 | 最终实测结果与显式保留的失败/未验边界 |
| --- | --- |
| **合流锚点对与回执** | `BACKEND_TIP = a1f288b88fa3d206652a1629e050da55580138ba`（`Ryuchen/xa-52-redis-chat-driver`） + `FRONTEND_TIP = 271d2331a71ab98329e211745944aef6940d6e7a`（`Ryuchen/xa-52-p1-people`）；派单号 `msg_a1935216a396`（`#52 e743`），**已收精确合流终审回执 `msg_5e06516a7c03` / `#52 e767`**（按 `#52 e785` 严格与 `#52 e768` 分列）。 |
| **组装、静态、定向后端、前端与冻结契约（ALL PASS）** | 1. **组装与路径互斥**：零引用变更组装、`107` BE + `266` FE = **`373`** 条互不相交路径、`5,137` 份追踪文件核验全部 **PASS**；<br>2. **静态与定向后端**：全套静态守卫、定向后端 **`128/130`**（`2` 项 MySQL 跳过）**PASS**；<br>3. **前端与精确冻结契约**：**`609/609`** 前端单测、**`393`** lint、**`3/3`** 构建、精确冻结 **`28/33`** 契约（**`22/22`** 生产者、**`30`** 项 Node 断言）全部 **PASS**。 |
| **显式保留的原始严格离线全量 SQLite 门禁 FAIL（`#52 e767` / `msg_5e06516a7c03`）** | 本次严格离线全量 SQLite 跑测结果**原样失败且必须完整保留，不得概括为全绿**：<br>- 发现 **`7,512`** 项、实际执行 **`7,347`** 项；<br>- 原始统计：**`677`** 失败（failures）/ **`417`** 错误（errors）/ **`2,005`** 跳过（skipped）；<br>- **与已清洗前轮 `msg_ab8950b0be64`（`#52 e751`）仅作计数对比**：**`949 -> 949`** 命中冻结已知失败清单、已执行测试中 **`0 -> 0`** 项非冻结业务失败、**`89 -> 89`** 项沙箱 `LiveServer` `socket.bind PermissionError`，另有该原始 run 内 **`165`** 个未执行测试体标为 **`UNVERIFIED`**。 |
| **独立配置的预绑定补充（`#52 e768`，与 `e767`/`msg_5e06516a7c03` 严格分列）** | 在 **`a1f288b8 + 271d2331` 与 `a3cbeb7d + 7ca00d05` 两对组合**上分别执行的独立配置预绑定补充运行：每对组合均收集并运行 **`165`** 项（含 **`35`** 跳过）、**`42`** 通过、**`86`** 失败、**`2`** 错误；全部 **`88`** 个失败 ID（`86 + 2`）均属于冻结已知失败清单，**原始全量门禁仍为 FAIL**。 |
| **显式保留的 `UNVERIFIED` 与后续合流边界** | 1. `msg_5e06516a7c03` 原始 run 内受沙箱阻断的 `LiveServer` 覆盖与 `165` 个未执行测试体（预绑定补充 `#52 e768` 虽另跑 `165` 项但原始全量门禁仍 FAIL）；<br>2. 合流快照上的真实 MySQL / Redis 运行；<br>3. 远端 GitHub Actions / Node 22 与 Owner 合入门禁；<br>4. 已验收前端推进（`d09360eb` → `0ff70ecd` → `0605aa5d`）已纳入历史合流快照 `a1f288b8 + 0605aa5d`（`msg_7843b466d9ec` / `#52 e843`），且最终前端末端已推进至 **`185db504`**（P4 Boss community decomposition `5027cf43` QA PASS via `msg_8c8de7366d1a` + CheckinPage reload recovery narrow fix `185db504` QA PASS via `msg_77bc24115129`），最终合流 QA settled verdict for `a1f288b8 + 185db504` on `4265b51d`: **`msg_c0ce3d80f788` / `#52 e962`** + `msg_a05993953849` / `#52 e966`。 |

### 5.2 前轮已清洗合流检查点：`a3cbeb7d + 7ca00d05`（`msg_ab8950b0be64` / `#52 e751`，替代原阶段回执 `msg_e71355af1ad4`）

| 核查维度 | 历史已清洗实测结果（供连续性对照与计数比较） |
| --- | --- |
| **合流锚点对与回执** | `BACKEND_TIP = a3cbeb7df46fe5ff7558e031ff31a2a91f4b6ffd`（`Ryuchen/xa-52-mysql-fixtures`） + `FRONTEND_TIP = 7ca00d05c95a6da224590df490452806dc01682e`（`Ryuchen/xa-52-people-deposit-dialog`）；最终回执 **`msg_ab8950b0be64` / `#52 e751`**（取代此前 `msg_e53cfa2c291c` 的阶段回执 `msg_e71355af1ad4`）。 |
| **组装、静态、前端、契约与 Chrome 检查（ALL PASS）** | 1. **组装与静态 / 定向后端**：零引用变更组装、`106` BE / `247` FE 零路径重叠、全套静态守卫、`128/130` 定向后端单测（`2` 项 MySQL 跳过）全部 **PASS**；<br>2. **前端与冻结契约**：**`604/604`** 前端单测、**`396`** lint、**`3/3`** 构建、冻结 **`28/33`** 契约（**`22/22`** 生产者、**`30`** 项 Node 断言）全部 **PASS**；<br>3. **浏览器真实联动**：Chrome 首次结账创建+重试（**`1`** 笔 `Order`、**`1`** 笔 `PAY`、**`1`** 个请求键、余额 **`100000 -> 80000`**、HTTP **`409 FUND_ALREADY_PROCESSED`** 返回原回执）与 **People Chrome `2/2`** 全部 **PASS**。 |
| **原始严格离线全量 SQLite 失败明细（前轮基准）** | 发现 **`7,512`** 项、执行 **`7,347`** 项、原始 **`677` 失败 / `417` 错误 / `2,005` 跳过**；去重 **`949`** 项命中冻结清单、已执行测试中 **`0`** 项非冻结业务失败、**`89`** 项非清单错误全为 `LiveServer setUpClass socket.bind PermissionError [Errno 1]`、**`165`** 个未执行测试体；**`3`** 项通知 HTTP 用例通过单次预绑定 `127.0.0.1` 监听器重跑 **`3/3 PASS`**；其余受沙箱阻断 `LiveServer`、合流快照 MySQL/Redis、远端 GitHub Actions/Node 22 与 Owner 合入门禁标为 **`UNVERIFIED`**。 |

### 5.3 先前合流检查点 PASS（`a3cbeb7d + 4309c3b8` `#52 e664` 与 `45fad905 + f13bd87c` `msg_589c7af1548d` §B）

| 核查维度 | 历史检查点实测结果（仅供连续性对照） |
| --- | --- |
| **阶段性合成浏览器检查点（`a3cbeb7d + 4309c3b8` · `#52 e664`）** | `BACKEND_TIP = a3cbeb7d` + `FRONTEND_TIP = 4309c3b8`：合成浏览器首次结账下单创建与响应丢失恢复实测 PASS（仅生成 **1 笔 `Order` / `PAY`** 与 **1 笔扣款**）。独立关联：`#52 e666`（People 失效浏览器基线）、`#52 e668`（本地预检）、`#52 e684`（`a3cbeb7d` API 契约基线）。 |
| **全量静态+双端测试零引用变更预演 #2（`45fad905 + f13bd87c` · `msg_589c7af1548d` §B）** | `BASE_SHA = 4265b51d`、`BACKEND_TIP = 45fad905`、`FRONTEND_TIP = f13bd87c`：`comm -12` 交集 **0**（104 后端 / 205 前端），**309/309** 字节与权限一致；规范摘要 0 / 分层 127/127 / `node --check` / `makemigrations` 2/2 / Ruff 102 文件 0 / 治理单测 116/116 / `#51` 5/5；Typecheck 4/4 / ESLint 398/398 / 单测 572/572 / 构建 3/3（363/363 Tailwind 选择器）/ Node 契约 4/4 PASS；65 refs 与 22 worktree 零污染。 |

### 5.4 早期历史检查点、独立浏览器实证与受限范围观测锚点

| 证据项 | 标识符 / 锚点 | 核心实测记录与分离边界说明 |
| --- | --- | --- |
| **早期中期合流预演与 Release 预检** | `msg_fe3c394f1934` §B · `msg_c7f239ebd430` · `e585` | 基于 `ba8a2961 + aa6548a4`：`comm -12` 0 重叠（101 后端 / 131 前端），`5,044/5,044` blob 一致、`115/115` 后端、`4/4` typecheck、`635/635` lint、`543/543` 单测、`3/3` 构建 PASS；`msg_c7f239ebd430` 为中期 Release 预检；`e585` 为临时 MySQL/Redis 同 ID 与结算阶段实库附证。 |
| **真机与本地浏览器独立对比锚点** | `msg_f65a40bfac28`、`msg_eafe9491bb32`、`#52 e647`、`#52 e656`、`#52 e742`、`#52 e753`、`#52 e776`、`#52 e769`/`e770`/`e780`、`#52 e773`/`e774`/`e775`、`#52 e762`、`#52 e781`、`#52 e784`/`e799` | 1. **`msg_f65a40bfac28`**（**三版本修复前复现**）与 **`msg_eafe9491bb32`**（**`f13bd87c` 修复后重跑实测**，[ADR 0002](adr/0002-frontend-loading-lifecycle-ownership.md)）；<br>2. `#52 e647`（`msg_45138f16f33e`）：`Notifications.tsx` 9/9 用例、89/89 一致 HTTP；<br>3. `#52 e656`（`msg_9160e94eeb1e`）：`d2d13c81` + `45fad905` 报价/解析冒烟（0 浏览器写入）；<br>4. **`#52 e742`**：P1 `People.tsx` 拆分（`271d2331`）单独绑定的浏览器实证；<br>5. **`#52 e753`**：P2 预拆分 `ClaimsPage` 筛选预填（`d09360eb`, QA PASS `msg_6dcfbe2df2a8` / `#52 e760`）精确本地浏览器实证；<br>6. **`#52 e776`**：P2 `Operations.tsx` 拆分（`0ff70ecd`, QA PASS `msg_96b51fe64bff` / `#52 e783`）单独附带的精确 `0ff70ecd + a1f288b8` **`25/25`** Chrome/Django 零写入重放与快照匹配实证（保留公开导出与直接 API/列表/审核调用签名），并据 **`#52 e785`** 核定 P3 范围的 **`16` 个实际 Catalog 调用方文件**；<br>7. **`#52 e769` / `e770` / `e780`**：`0ff70ecd` 原样保留既有 `#operation-birthday` 草稿缺陷（`e769`），现已由 `xa-52-member-settings-draft @ 0605aa5d`（`msg_9799f5ff0603` 仅离线 DOM/Mock API 套件）完成窄修；真实 Chrome/Django 实证另记于 **`e770` / `e780`**（编辑/保存、零写入重置、提交后 `503`、失败重读保留草稿与锁定、成功重读应用已保存快照并保留共享待审区、`核对后解除` 显式解锁且不再发 `PUT`）；<br>8. **`#52 e773` / `e774` / `e775`**：P3 `Catalog.tsx` 相关基线——`e773` 为 `d09360eb + a1f288b8` 上 `ServicesPage` Chrome/Django 基线（`25` GET / `0` 写）；`e774` 为已复现的玩法筛选选中遮蔽缺陷（**独立排队于保持行为不变的 P3 结构拆分之外**）；**`e775`**（按 `#52 e785` 精度修正）为**可丢弃玩法行为实证（disposable gameplay behavior proof）**（`16` 个实际 Catalog 调用方文件由 `#52 e776` 核定，正由活跃 Slot 2 `xa-52-p3-catalog` 在 `0605aa5d` 上承接并保留 `/promotions` 与 `/service-items`）；<br>9. **`#52 e762` 与 `#52 e781`（未来 P4 浏览器矩阵分列记录）**：**`#52 e762`** 为排队 P4 `boss/community.tsx` 真实单抽提交、响应丢失重载及同 ID 重试返回相同结果实证（`1` 次抽奖 / `1` 个批次 / `1000 -> 900` 扣减 / `1` 份奖品）；**`#52 e781`** 与 `e762` 严格分列，记录十连抽提交、响应丢失与同 ID 重放、有序抽取及**第十抽非积分保底（tenth-draw non-points guarantee），明确区分于累计保底（cumulative pity）**；<br>10. **`#52 e784`/`e799`（临时实证）**：**`#52 e784`**（精确候选重跑仍待执行）已收最终结果 `#52 e799`。另附 `#52 e845` 记录 7 个精确 P4 Chrome/Django 重放 on `5027cf43 + a1f288b8`。
| **Setup-isolated 后端与依赖所有权观测** | **`#52 e752`** | 归入 P2 `Operations.tsx`（`0ff70ecd`）验证范围（路由/权限外壳、`ClaimsPage` 查询/详情/草稿、process 上的 **`expected_details`** / **`expected_status`** / **`expected_terms`** 与 tag 动作上的 **`expected_tag`**〔`Operations` 无 `expected_version` 字段〕、3 处 `MutationInline` 调用方）；其附带的**受限范围后端预绑定监听（scoped backend prebound-listener）与过期状态 `409` 详情观察（stale-STATUS-409 detail observations）继续与合流门禁及浏览器基线严格分列**。 |

---

## 6. 当前在研与排队后续（Backlog）及 Owner 合入门禁

- **当前已通过 QA 收官基线**：后端 **`a1f288b8`**（`Ryuchen/xa-52-redis-chat-driver`，`msg_9861a972e804`，`#52 e738`） + 前端 **`8c30c0b3`**（`Ryuchen/xa-52-boss-lottery-fix @ 8c30c0b3`，父提交 `3e696363` → `579dee96` → `8c30c0b3`，独立 QA PASS `msg_1c83e706a7ab` / `#52 e836/e842`）。
- **历史已结单合流检查点**：**`a1f288b8 + 0605aa5d`**（**`msg_7843b466d9ec` / `#52 e843`**，基于 `4265b51d`）：Assembly/static/targeted BE (`128/130`, 2 MySQL skips)/FE (`622/622`, `383` lint, `3/3` builds)/frozen `28-of-33` contracts (`22/22` producers, `30` Node assertions) ALL PASS；preserves raw strict-offline full SQLite gate FAIL (`7,512` discovered, `7,347` executed, `677` failures / `417` errors / `2,005` skipped; vs `msg_5e06516a7c03`: `949->949` frozen, `0->0` non-frozen business failures, `89->89` sandbox LiveServer bind PermissionErrors, `165->165` unexecuted bodies UNVERIFIED); keep #52 e768 prebound supplement strictly separate。
- **最新 settled final combined QA verdict for `a1f288b8 + 185db504` on `4265b51d`**：**`msg_c0ce3d80f788` / `#52 e962`** + `msg_a05993953849` / `#52 e966`：Disjointness & static/targeted gates PASS (107 BE / 324 FE / 7 Docs disjoint paths (0 pairwise overlap, 0 migration paths), 5,195 tracked files verified, 27/27 architecture guards, 127 layering edges (0 new), 6 digest ratchets, makemigrations dry-run clean, Ruff & node --check scripts/asgi-chat-network.cjs PASS, 128/130 targeted SQLite + 2 MySQL row-lock skips); Frontend gates PASS (4/4 typecheck, 346 lint (0 new, 0 no-floating-promises), raw first attempt 644+1 ENOTEMPTY (people-deposit-dialog.test.ts admin/node_modules/.vite/deps) preserved + isolated retry 648/648 PASS (0 skips), 3/3 builds, 0 runtime SCCs); Frozen 28/33 contracts PASS (22/22 Django fixture producers, 30 Node assertions across 28 unique contracts; 5 legacy deferred assumptions preserved separately). Exact final checkout 3/3 and one debit: `#52 e925`. Separate final-pair 165-case prebound supplement: `#52 e885` matching e768 IDs. Strict-offline full SQLite raw gate FAIL explicitly preserved: 7,512 discovered / 7,347 executed / 677 failures / 417 errors / 2,005 skipped; vs `msg_7843b466d9ec`: 949→949 frozen, 0→0 non-frozen business failures, 89→89 sandbox LiveServer bind PermissionErrors, 165→165 unexecuted bodies UNVERIFIED. Final Local Pre-Release Check CONFIRMED (`msg_a05993953849` / `#52 e966`) on linear lineages from `4265b51d` (BE 8 commits to `a1f288b8`, FE 32 commits to `185db504`, Docs on `xa-52-governance-docs`), clean primary checkout, rollback anchor `develop/origin/develop @ 6f7337deaa1607e1cdc412416f9df27925b0993e` untouched, `Ryuchen/develop` untouched at `68d83cad`, #38 canceled & excluded, release-side standalone smoke on `a1f288b8` (116 ran: 115 pass + 1 conditional no-Node skip; #51 dual-store 5/5 OK); explicitly preserve all UNVERIFIED environment boundaries gated before any merge/push/PR/deploy: real MySQL/Redis on combined snapshot, 165 sandbox-blocked LiveServer bodies, remote GitHub Actions/Node 22 CI, and explicit owner merge/release approval.
- **P4 Boss community decomposition PASS**：`Ryuchen/xa-52-p4-boss-community @ 5027cf4351609bf509d79348cf34cf5560761375`（parent `8c30c0b3`; 18 files `+2900/-1916`, community.tsx 1915→10 LOC barrel + 15 submodules ≤ 420 LOC, ESLint baseline 383→346, 642/642 tests）QA PASS via `msg_8c8de7366d1a`，证据日志 `#52 e847`（正式验收）与 `#52 e845`（7 个精确 P4 Chrome/Django 重放 on `5027cf43 + a1f288b8`）。Post-P4 queue: CheckinPage reload recovery narrow fix (`#52 e826`/`e827` + `#52 e844`) assigned to `bot:共享研发·界面`. Frontend tip advanced to **`185db50420977002b61147c8dc6f1c3cdde68cc4`**（branch `Ryuchen/xa-52-boss-checkin-hydration`, chain `5027cf43 → 4c1dc122 → 478d33c8 → 185db504`; 2 files changed: `CheckinPage.tsx` +23/-10, `community-decomposition.test.ts` +418/-29, 346 lint, 648/648 tests, 3/3 builds）QA PASS via `msg_77bc24115129`（证据日志 `#52 e881` / `e891`），另附 real-Django/cross-date/makeup evidence `#52 e866` / `e867` / `e868` / `e872` / `e873`, keeping same-cycle checkin:<business cycle> key, no expected_date filter, requestScope without todayDate, and 5027cf43/4c1dc122/478d33c8 negative controls. Final-pair combined QA for `a1f288b8 + 185db504`: Vite cache first attempt had 644 pass + 1 ENOTEMPTY error removing `admin/node_modules/.vite/deps`; isolated retry achieved **648/648 PASS**, 0 skips, 3/3 builds (`msg_4f33fc589051`). Final settled verdict for `a1f288b8 + 185db504` on `4265b51d`: `msg_c0ce3d80f788` / `#52 e962` + `msg_a05993953849` / `#52 e966`（strict-offline full SQLite raw gate FAIL explicitly preserved: 7,512 discovered / 7,347 executed / 677 failures / 417 errors / 2,005 skipped; vs `msg_7843b466d9ec`: 949→949 frozen, 0→0 non-frozen business failures, 89→89 sandbox LiveServer bind PermissionErrors, 165→165 unexecuted bodies UNVERIFIED）。
- **合并、推送与发布门禁**：在未满足下列条件前，**禁止**跨谱系执行 `git merge`、`git push`、提 PR 或部署（`#38` 维持 `Canceled`）：
  1. 取得 **P4 Boss community decomposition `5027cf43`**（`Ryuchen/xa-52-p4-boss-community @ 5027cf43`, parent `8c30c0b3`; 18 files `+2900/-1916`, community.tsx 1915→10 LOC barrel + 15 submodules ≤ 420 LOC, ESLint baseline 383→346, 642/642 tests）的正式验收回执 **`msg_8c8de7366d1a` / `#52 e847`**（另附 7 个精确 P4 Chrome/Django 重放 on `5027cf43 + a1f288b8`：`#52 e845`），以及 CheckinPage reload recovery narrow fix `185db504` QA PASS via `msg_77bc24115129`（证据日志 `#52 e881` / `e891`）；
  2. 显式记录与复核未覆盖环境（`a1f288b8` 在 macOS 本地未验的 WSL/Docker 容器启动器、`0605aa5d` `msg_9799f5ff0603` 仅离线 DOM/Mock API 范围与 `#52 e770`/`e780` 分列 Chrome/Django 实证、`#52 e784`/`e799` 临时 VIP 预览测试精确候选重跑、`#52 e767` / `msg_5e06516a7c03` 与 `#52 e751` 中标为 `UNVERIFIED` 的原始 `165` 未执行测试体与 `#52 e768` 预绑定补充后原始全量门禁仍 FAIL / 受沙箱阻断 `LiveServer` 覆盖 / 合流快照真实 MySQL 与 Redis / 远端 GitHub Actions 与 Node 22、`a3cbeb7d` `13306` 端口与 `deploy/local-validation.sh:67-70` 配置对齐、另一种混合并发交错、`#52 e752` 受限后端预绑定监听与过期状态 `409` 详情观察之独立边界、5 项遗留政策假设、`D-01`..`D-09`、`admin/Orders.tsx` `enumLabel` 文案评审）；
  2. 显式记录与复核未覆盖环境（`a1f288b8` 在 macOS 本地未验的 WSL/Docker 容器启动器、`0605aa5d` `msg_9799f5ff0603` 仅离线 DOM/Mock API 范围与 `#52 e770`/`e780` 分列 Chrome/Django 实证、`#52 e784` 临时 VIP 预览测试精确候选重跑、`#52 e767` / `msg_5e06516a7c03` 与 `#52 e751` 中标为 `UNVERIFIED` 的原始 `165` 未执行测试体与 `#52 e768` 预绑定补充后原始全量门禁仍 FAIL / 受沙箱阻断 `LiveServer` 覆盖 / 合流快照真实 MySQL 与 Redis / 远端 GitHub Actions 与 Node 22、`a3cbeb7d` `13306` 端口与 `deploy/local-validation.sh:67-70` 配置对齐、另一种混合并发交错、`#52 e752` 受限后端预绑定监听与过期状态 `409` 详情观察之独立边界、5 项遗留政策假设、`D-01`..`D-09`、`admin/Orders.tsx` `enumLabel` 文案评审）；
  3. 由仓库 **Owner 显式批准**后，再按 [AGENTS.md](../../../AGENTS.md#分支与合并) 流程执行合并与推送。
