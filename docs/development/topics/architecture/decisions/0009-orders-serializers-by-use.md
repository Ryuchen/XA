# ADR 0009：`orders/serializers.py` 按用途分模块，原文件只做 re-export

- 状态：已采纳（2026-12-08，第 19 轮）
- 影响面：`orders/serializers*.py`、`from orders.serializers import ...` 的调用方

## 背景

`orders/serializers.py` 1799 行装 9 个序列化器，其中 `OrderSerializer` 一个类 1142 行，
订单读、下单、评价三类互不相干的字段全挤在一个文件里。改评价字段也要滚过一千多行订单逻辑。

## 决策

1. **按用途分四个模块**：
   - `serializers_catalog.py`：服务项目（`ServiceItemSerializer`、`ServiceItemDetailSerializer`）；
   - `serializers_orders.py`：订单读（`OrderListSerializer`、`OrderSerializer`、期望服务/报价两个小类、
     `reservation_origin` 辅助函数）；
   - `serializers_create.py`：下单（`CreateOrderSerializer`）；
   - `serializers_evaluations.py`：评价（`EvaluationSerializer`、`CreateEvaluationSerializer`）。
2. **`serializers.py` 保留为门面**：只 re-export 加 `__all__`，≤120 行、不得有类定义。
   仓库里 `from orders.serializers import X` 的路径不变，避免一次改所有调用方。
3. **跨模块引用走模块间 import**：`serializers_orders` 引 `serializers_catalog`，
   `serializers_create` 引 `serializers_orders`，方向单向，不回头引门面。

## 守卫

`config/test_architecture_baseline.py::TestOrdersSerializersSplit`（3 项）：门面无类定义、
每个序列化器都能从门面拿到同一个对象、门面不超过 120 行。

## 后果与代价

- 好处：改某类接口只动一个 100–1800 行的文件；门面冲突降到接近零。
- 代价：多一层 re-export；`serializers_orders.py` 仍有 1818 行，`OrderSerializer` 本身没拆——
  拆类要把 1142 行的 `to_representation`/`SerializerMethodField` 按段落切成 mixin，属另一轮的事。
