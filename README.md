# Alpha Sentinel · 个人资产纪律管理中台

> "不是为了赚更多，而是让每一分本金都有尊严地退场。"

---

## 项目定位

Alpha Sentinel 是一个面向个人投资者的**资产纪律管理中台**，核心使命是执行「金渐成」体系：通过精确追踪每笔交易的现金流，计算并最终实现**零成本持仓**——即 `net_invested_capital`（净投入本金）转为负数的状态，此时持有股票的真实成本已被卖出收益完全覆盖，后续盈利皆为纯利润。

---

## 核心业务法则：金渐成体系

### 关键指标定义

| 指标 | 公式 | 含义 |
|------|------|------|
| `net_invested_capital` | Σ(买入总额) − Σ(卖出总额) | 净投入本金，**允许为负数**，负数即零成本状态 |
| `dynamic_cost_per_share` | `net_invested_capital` ÷ `current_shares` | 动态成本，反映每股真实持有成本 |

### 零成本判定

```
net_invested_capital < 0
    → 已通过部分卖出收回全部本金
    → 当前持仓为"零成本"状态
    → 前端以醒目绿色高亮显示（系统灵魂设计）
```

### 不变量

- `net_invested_capital` 永远允许为负数，**禁止任何非负校验**
- 清仓（`current_shares == 0`）时，`dynamic_cost_per_share` 设为 `None`（禁止除零）
- 所有金额计算精确到小数点后 **4 位**（ROUND_HALF_UP）

---

## 系统架构

### 多市场资金池（物理隔离）

```
┌─────────────────────────────────────────────────────────┐
│                    外部金库 (external_safe_box)           │
│              银行账户 / 已提现利润池                        │
└──────────────┬──────────────────────┬────────────────────┘
               │ DEPOSIT              │ WITHDRAW
               ▼                      ▲
┌──────────────────────┐  ┌──────────────────────┐
│  A股现金池            │  │  港美股现金池           │
│  cash_a_share        │  │  cash_hk_us           │
│  (A股券商账户)        │  │  (港美股券商账户)       │
└──────────┬───────────┘  └──────────┬────────────┘
           │ BUY / SELL              │ BUY / SELL
           ▼                         ▼
    A股持仓 Holdings           港美股持仓 Holdings
    (market=A_SHARE)           (market=HK_US)
```

**铁律：三池绝对物理隔离，严禁跨池划用资金。**

### 技术栈

| 层级 | 技术 |
|------|------|
| API 层 | FastAPI 1.x（异步就绪） |
| ORM 层 | SQLAlchemy 2.x（Mapped / mapped_column） |
| 存储层 | SQLite（`alpha_sentinel.db`，单文件） |
| 精度层 | Python `decimal.Decimal`，全链路 ROUND_HALF_UP |
| 前端 | 单页 HTML + Tailwind CSS CDN，深色极客风 |

### 数据表结构

```
transactions    — 所有交易流水（含入出金，不可变账本）
holdings        — 持仓快照，复合主键 (ticker, market)
portfolio_state — 单行全局资金池状态表（id=1 singleton）
```

---

## 快速启动

```bash
# 首次运行或 schema 变更后，删除旧库
rm alpha_sentinel.db

# 启动后端（自动建表）
uvicorn app.main:app --reload

# 打开前端（直接双击或拖入浏览器）
open index.html
```

### 推荐的首次操作流程

1. **DEPOSIT** → 向 A股或港美股资金池注入初始资金
2. **BUY** → 买入股票（系统自动从对应池扣减）
3. **SELL** → 卖出股票（资金自动回笼到对应池）
4. **WITHDRAW** → 将利润从券商提现到外部金库
5. 观察 `net_invested_capital` 是否转负 → 零成本达成

---

## 项目文件说明

```
alpha_sentinel/
├── app/
│   ├── db.py          # ORM 模型 + 枚举定义
│   ├── schemas.py     # Pydantic 请求/响应模型
│   ├── services.py    # 核心业务逻辑（资金流转 + 零成本计算）
│   └── main.py        # FastAPI 路由层
├── index.html         # 前端单页应用
├── README.md          # 战略总纲（本文件）
├── Conventions.md     # 工程与美学法典
├── Decisions.md       # 架构决策日志
└── .cursor/rules/
    └── alpha-sentinel.mdc  # Cursor AI 全局强制纪律
```
