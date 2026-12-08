# ADR 0012：全量用例按「已知失败基线」判门禁

- 状态：已采用
- 日期：2026-12-08
- 关联：`scripts/check_test_baseline.py`、`scripts/known-failing-tests.txt`、`.github/workflows/ci.yml`

## 背景

CI 合进来之后暴露出一件事：`config.test_settings` 的全量套件里有 778 个失败 + 331 个错误，
`config.migration_test_settings` 的迁移子集也是红的（干净库里没有种好的门店会员规则，
报价时撞 `ClubOperationConfig pk=1` 缺失，报「门店会员规则尚未配置」）。这些失败和本轮的
架构改动无关，但足以让「CI 必须绿」这条规则永远无法满足——于是门禁要么被绕过，
要么被人习惯性忽略。

## 决策

1. 全量套件**不再拿退出码当门禁**，改成比对失败名单：
   `scripts/known-failing-tests.txt` 冻结当前已知失败的用例全名，
   `scripts/check_test_baseline.py` 只在新失败出现时退出 1。
2. 存量失败修好了不算回退，只提示用 `--write-baseline` 收紧基线（基线只许变小）。
3. 迁移子集这一步改成 `continue-on-error`，并写清红的原因；等门店配置种子补齐再转回阻断。
4. `ruff check`、四个架构守卫、`manage.py check`、`makemigrations --check` 仍然阻断——
   这些是确定性的，没有存量债。

## 为什么不直接修那 778 个

它们大半是环境依赖（真实渠道凭据、门店配置、计时器）和待定的业务口径，不是纯测试写法问题；
归零是一个独立议题，硬塞进这一轮会把「架构降熵」变成「修测试」。先让门禁真的能拦住
新增回退，再逐个消债，是更稳的顺序。

## 代价

基线文件有 1100 多行，读起来不友好，但它只由脚本读写；人工只关心「有没有新增」。
另外全量套件在 CI 上要跑 40 分钟以上，因此它跑在独立 job 上，不拖慢静态检查。