# Decisions.md · Alpha Sentinel 架构决策日志

> 本文件记录所有重大架构与业务逻辑决策，按时间倒序排列。
> 每次完成复杂功能重构后，AI Agent 必须主动提示更新本文件。

---

## 决策格式模板

```
### [日期] 决策标题
- **背景**：为什么需要这个决策
- **决策内容**：具体做了什么
- **影响范围**：哪些文件/模块受影响
- **不可逆性**：是否需要删除旧数据库
```

---

## 决策记录

---

### [2026-05-02] 架构升级决策：引入只读行情富化层与纪律信号阈值（V1.8）

- **背景**：V1.7 之前的看板只展示静态成本数据，无法可视化"当前是否触发止盈/买入纪律"。需要拉取实时行情来计算浮动盈亏率，并将三档纪律线（+30% 止盈 / −10% 买入 / 静默区间）渲染为高对比度视觉信号，用 UI 强制执行投资纪律。
- **决策内容**：
  - 引入 `yfinance` 作为行情数据源，定义只读富化层（never persisted），通过 `app.services.enrich_holding_snapshots()` 在 API 响应前合并 `current_price` / `current_value` / `pnl_ratio` 三个字段。
  - 数据库 schema 完全不变，账本不可变性约束 100% 保留——行情数据只活在响应序列化阶段。
  - 股票代码自动映射规则：US 直通；HK 后缀 `.HK`；A股按首位数字启发式判断 `.SS`（6开头沪市）/ `.SZ`（0/1/3开头深市）/ `.BJ`（4/8开头北交所）。
  - 并发拉取（`ThreadPoolExecutor`，max_workers=8，单个 5s 超时，整批 8s 上限），60 秒 TTL 内存缓存防止刷屏轰炸 Yahoo。任何拉取失败都静默降级返回 `None`，不影响账本可用性。
  - 零成本持仓（`dynamic_cost_per_share ≤ 0`）刻意 `pnl_ratio = None`，因为成本基线非正时盈亏率没有数学意义；它们继续保留独占的「零成本」徽章。
  - 前端表格新增 3 列（当前市价 / 当前市值 / 浮动盈亏），盈亏率单元格根据阈值动态切换 CSS 类：`pnl-take-profit`（橙色脉冲发光）/ `pnl-buy-signal`（绿色加粗）/ `pnl-muted`（静默灰）。盈亏列右侧附加 `⚡ 止盈触发` 或 `▼ 买入触发` 徽章，与零成本徽章互斥（不重叠堆叠）。
- **影响范围**：`app/schemas.py`（HoldingSnapshot 加 3 个 Optional Decimal 字段）、`app/services.py`（新增 quote 模块：to_yahoo_symbol / fetch_quotes / enrich_holding_snapshots，原有账本逻辑零修改）、`app/main.py`（`/api/holdings` 和 `/api/account/status` 改为返回 enriched 数据，`/api/trade` 保持原样不拉行情以保证写路径低延迟）、`index.html`（表格 6 列扩为 9 列、新增止盈/买入 CSS 类与徽章动画、扩展图例）。
- **不可逆性**：**否**。无 schema 变更、无数据迁移、无破坏性改动；前端响应字段全部 Optional，旧版本前端调用新后端可向后兼容（缺失字段安全忽略）。yfinance 不可用时整套富化层自动失活，账本系统正常工作。

---

### [2026-05-01] 架构升级决策：引入盈透模式，统一海外 USD 购买力资金池（V1.7）

- **背景**：V1.6 将港股和美股分为独立的 HKD 和 USD 现金池，但这与盈透证券（IBKR）等全球券商的实际运作方式不符。IBKR 以 USD 为基础货币，购买港股时底层直接冻结/扣减 USD，无需维护独立 HKD 池。强行分离 HKD 池反而造成资金归属错误和余额管理困难。
- **决策内容**：废弃 `cash_hkd`，将港股和美股统一使用 `cash_usd`（海外券商 USD 基础货币池）。新增 `exchange_rate` 参数（默认 1.0）：买卖港股时，持仓资产账本仍以 HKD 记录（保持净投入本金的真实币种），但现金池扣减量 = `price × shares ÷ exchange_rate`，从 USD 池精确扣减美元等价值。`Transaction` 表新增 `exchange_rate` 列记录每笔港股交易使用的汇率，形成完整审计链。
- **影响范围**：`db.py`（PortfolioState 移除 cash_hkd、Transaction 增加 exchange_rate 列）、`schemas.py`（TradeRequest 加 exchange_rate 字段、PortfolioStateSnapshot 从四池降为三池）、`services.py`（`_get/_set_market_cash` HK_STOCK 路由至 cash_usd、新增 `_cash_delta()` 换算函数）、`main.py`（版本号升至 1.7.0）、`index.html`（恢复 3 张资金池卡片、港股表单动态显示汇率输入框、提交后展示 USD 实际扣减额）。
- **不可逆性**：**否（无需删库）**。`_run_migrations()` 自动处理：若存在旧 `cash_hkd` 列，其余额自动合并入 `cash_usd`；`transactions` 表自动添加 `exchange_rate` 列（历史记录默认 1.0）。

---

### [2026-05-01] 架构升级决策：港美股池拆分为 HK_STOCK / US_STOCK，实现四池多币种独立核算（V1.6）

- **背景**：V1.5 将港股（HKD）和美股（USD）合并在单一 `cash_hk_us` 资金池中，导致港币与美元 1:1 混同计算，产生严重的币种计算错误（如港股买入消耗 USD，美股卖出增加 HKD）。币种与市场必须严格绑定。
- **决策内容**：废弃 `cash_hk_us` 双币种混合池，拆分为 `cash_hkd`（港股/港币）和 `cash_usd`（美股/美元），新增 `cash_cny`（A股/人民币，原 `cash_a_share`），`external_safe_box` 更名为 `cash_external`。`Market` 枚举从两值（`HK_US`/`A_SHARE`）扩展为三值（`A_SHARE`/`HK_STOCK`/`US_STOCK`）。现金路由逻辑改为三路独立精准路由。
- **数据迁移策略**：`_run_migrations()` 函数实现原地 SQLite 字段追加，`cash_a_share` → `cash_cny`（数值复制），`external_safe_box` → `cash_external`（数值复制），`cash_hk_us` → `cash_hkd=0 + cash_usd=0`（旧混合余额**无法拆分，归零**，用户须重新入金）。`holdings`/`transactions` 表中所有 `HK_US` market 值批量迁移为 `HK_STOCK`（用户须手动将美股记录的 market 修正为 `US_STOCK`）。
- **影响范围**：`db.py`（Market 枚举、PortfolioState 列名、`_run_migrations`）、`schemas.py`（PortfolioStateSnapshot / AccountStatusResponse 字段名）、`services.py`（`_get_market_cash` / `_set_market_cash` 三路路由、`get_or_create_portfolio_state` 字段名、`MARKET_LABELS` 字典）、`main.py`（AccountStatusResponse 字段映射）、`index.html`（4 张资金池卡片、三市场下拉、三币种分组汇总、货币前缀动态显示）。
- **不可逆性**：**部分**。无需删库，`_run_migrations()` 在启动时自动追加新列。但旧 `cash_hk_us` 余额**无法自动分配**到 HKD/USD，须用户重新执行入金操作补录。旧 `HK_US` 市场的美股持仓须用户手动修正 market 字段。

---

### [2026-04-27] 架构升级决策：启用三资金池物理隔离模型（V1.5）

- **背景**：V1.0 采用单一现金池模型，无法区分 A 股、港美股、外部银行账户的资金边界，与用户真实的多券商账户结构不符，导致资金归属模糊、无法追踪跨账户资金流转。
- **决策内容**：废弃单一现金池，启用 `cash_hk_us`（港美股券商）、`cash_a_share`（A股券商）、`external_safe_box`（外部银行/提现利润）三资金池物理隔离模型，以真实映射现实券商物理账户结构。新增 `DEPOSIT`（外部金库→券商）和 `WITHDRAW`（券商→外部金库）两种操作类型。BUY 操作强制检查对应市场资金池余额，SELL 操作回笼资金到对应市场资金池。
- **影响范围**：`db.py`（新增 `Market` 枚举、`PortfolioState` 表、`Holding` 改为复合主键）、`schemas.py`（`TradeRequest` 新增 `market` 必填字段）、`services.py`（`apply_trade` 完整重构）、`main.py`（新增 `/api/portfolio` 端点）、`index.html`（顶部三池卡片、市场选择器、入出金联动）
- **不可逆性**：**是**。需删除旧 `alpha_sentinel.db` 重新初始化，数据库结构破坏性变更（Holdings 主键变更、Transactions 新增 NOT NULL 列）。

---

### [2026-04-26] 初始化决策：V1.0 系统上线，建立零成本核心算法

- **背景**：从零开始构建「金渐成」资产纪律追踪系统。
- **决策内容**：以 `net_invested_capital`（净投入本金）为核心指标，允许其为负数（零成本状态），配合 `dynamic_cost_per_share`（动态成本）追踪每股真实持仓成本。清仓时 `dynamic_cost_per_share` 强制置 `None`（防除零）。前端采用深色极客风，负值净成本使用绿色高亮（系统灵魂设计）。
- **影响范围**：全量初始化，`db.py`、`schemas.py`、`services.py`、`main.py`、`index.html`
- **不可逆性**：初始建立，不适用。

---

<!-- 在此之上插入新决策记录 -->
