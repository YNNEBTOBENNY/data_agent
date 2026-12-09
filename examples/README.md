# 示例：电商样例库 + 语义模型

本目录把「样例数据库 + 示例语义模型」集中在一起，方便本地快速起一套只读电商库、跑通「连接数据源 → 采集元数据 → 配置语义模型 → 自然语言取数」的完整链路。

## 目录结构

```
examples/
├── docker-compose.yml          # MySQL + PostgreSQL 样例库编排（host 网络）
├── data/
│   ├── mysql/init.sql          # MySQL 样例数据（fact_orders + dim_customers）+ 只读账号
│   └── postgres/init.sql       # PostgreSQL 样例数据（同上）
└── semantic-models/
    ├── order_model.yaml        # 订单语义模型（营收/订单数/客单价 + 地区→省→市→门店层级）
    └── customer_model.yaml     # 客户维度语义模型（会员等级/客户姓名/客户城市）
```

## 1. 启动样例库

```bash
cd examples
docker compose -f docker-compose.yml up -d
```

- MySQL 监听 `3306`，PostgreSQL 监听 `5434`（`5432` 常被其他服务占用）。
- 库名均为 `ecommerce`，只读账号 `readonly` / `readonly_pw`（仅 SELECT 权限）。
- 本编排使用 `network_mode: host`（嵌套 Docker 环境下 bridge 端口映射不通）。

## 2. 样例数据说明

`data/*/init.sql` 内是**手工编造的电商演示数据**（非真实业务数据）：

| 表 | 字段 | 说明 |
|---|---|---|
| `fact_orders` | order_amount / region / province / city / store / order_time / customer_id / status | 订单事实表，含「地区→省→市→门店」四级地域层级与 UTC 下单时间 |
| `dim_customers` | customer_id / customer_name / city / vip_level | 客户维度表 |

## 3. 示例语义模型

`semantic-models/*.yaml` 是配套这两个表的语义模型，可直接粘贴到平台「语义模型」页创建：

- `order_model.yaml`：度量「营收 = SUM(order_amount)」「订单数 = COUNT(*)」「客单价 = AVG(order_amount)」，维度层级「地区→省→市→门店」，并 `joins` 关联 `customer_model`。
- `customer_model.yaml`：客户维度（会员等级 / 客户姓名 / 客户城市）。

## 4. 完整使用流程

1. 起样例库（见上）。
2. 启动后端 + 前端（见根 `README.md`）。
3. 前端「管理」页 → 新增数据源，填 MySQL 连接信息（`127.0.0.1:3306` / `ecommerce` / `readonly` / `readonly_pw`）。
4. 点「采集元数据」，系统读取 `fact_orders` / `dim_customers` 表结构。
5. 「语义模型」页 → 创建，粘贴 `semantic-models/order_model.yaml` 与 `customer_model.yaml`。
6. 「查询」页选该数据源，问「各地区的营收是多少？」验证链路。
