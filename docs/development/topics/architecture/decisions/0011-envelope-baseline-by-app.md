# ADR 0011：守卫基线按 app 聚合，不按文件冻结

- 状态：已采用
- 日期：2026-12-08
- 关联：ADR 0010、`scripts/check_canonical_envelope.py`

## 背景

响应外壳守卫把「哪个文件里还有几处手写错误体」按文件路径冻结。引入它的那几轮
是原地改，没暴露问题；等到 `console/views.py` 拆成 7 个领域模块、`users/views.py`
拆成 4 个之后，同一批手写错误体搬进了新文件名，基线里没有这些键，守卫就报
「3 个文件新增了回退」——`console/views_orders.py` 21 处、`console/views_people.py`
6 处、`users/views_profile.py` 3 处全部是搬过去的旧代码。

这和 ADR 0010 是同一类错误：基线键绑在文件路径上，文件一搬家就被判成回退。

## 决策

1. 基线改为按 **app** 聚合：`{"console": 27, "orders": 17, ...}`，语义是
   「这个 app 还有多少处手写错误体，只许减少」。
2. 报告仍给出具体文件和行号，收敛时照着改即可，只是不拿文件当门禁键。
3. 顺手删掉 `main()` 里 `return 1` 之后的不可达代码，`--report` 变成真正可用的
   观测入口（之前被提前 return 挡住）。

## 证据

聚合前后总量一致：11 个文件 / 60 处 → 5 个 app / 60 处，按 app 求和逐项相同
（console 27、orders 17、wallet 12、users 3、club_accounts 1）。
`python3 scripts/check_canonical_envelope.py` 通过。