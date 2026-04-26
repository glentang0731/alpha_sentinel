# Conventions.md · Alpha Sentinel 工程与美学法典

> 本文件定义所有代码贡献必须遵守的规范，由 AI Agent 和人类开发者共同执行。

---

## 一、后端规范（FastAPI + SQLAlchemy + SQLite）

### 1.1 数学精度纪律（最高优先级）

```python
# ✅ 正确：所有金额运算使用 Decimal，统一 ROUND_HALF_UP
from decimal import Decimal, ROUND_HALF_UP

FOUR_DP = Decimal("0.0001")
SIX_DP  = Decimal("0.000001")

def quantize_money(value: Decimal) -> Decimal:
    return value.quantize(FOUR_DP, rounding=ROUND_HALF_UP)

# ❌ 禁止：float 参与金额计算
total = price * shares          # float 运算，精度损失
total = float(price) * shares   # 同上，禁止
```

- 所有货币字段在数据库中存储为 `NUMERIC(18, 4)`
- 成本字段（`dynamic_cost_per_share`）精确到 6 位：`NUMERIC(18, 6)`
- 从数据库取值后立刻转为 `Decimal(str(value))` 再参与计算

### 1.2 防除零纪律

```python
# ✅ 正确：清仓时必须将 dynamic_cost_per_share 置为 None
holding.dynamic_cost_per_share = (
    None
    if holding.current_shares == 0
    else recompute_dynamic_cost(holding.current_shares, Decimal(holding.net_invested_capital))
)

# ❌ 禁止：不判断 current_shares 直接除法
cost = net_invested_capital / current_shares  # 可能 ZeroDivisionError
```

### 1.3 净投入本金非负校验禁令

```python
# ❌ 绝对禁止：对 net_invested_capital 添加非负约束
CheckConstraint("net_invested_capital >= 0", ...)  # 违反零成本体系
Field(..., ge=0)  # 在 HoldingSnapshot 中禁止

# ✅ 正确：net_invested_capital 可以为任意实数（含负数）
net_invested_capital: Decimal  # 无约束
```

### 1.4 资金池隔离纪律

```python
# ✅ 正确：BUY 操作只扣减对应市场的资金池
if market == Market.HK_US:
    state.cash_hk_us -= total_amount
else:
    state.cash_a_share -= total_amount

# ❌ 禁止：跨池混用
state.cash_hk_us -= total_amount  # A股操作却动了港美股池
```

### 1.5 ORM 规范

- 使用 SQLAlchemy 2.x `Mapped` / `mapped_column` 语法，禁止使用 Column 旧语法
- 所有枚举字段使用 `SqlEnum(EnumClass, native_enum=False)` 保证 SQLite 兼容
- Holding 主键为复合键 `(ticker, market)`，`db.get(Holding, (ticker, market))` 获取

### 1.6 错误处理规范

```python
# ✅ 正确：业务错误用 TradeValidationError，HTTP 层统一捕获
raise TradeValidationError("A股资金池余额不足：可用 1000.0000，需要 2000.0000")

# ❌ 禁止：在 services.py 中直接抛 HTTPException
raise HTTPException(...)  # 服务层不知道 HTTP 的存在
```

---

## 二、前端规范（HTML + Tailwind CSS）

### 2.1 深色极客风主题（不可更改）

```
背景色：bg-gray-950   (#030712)
卡片面：bg-white/3 + border border-white/8
主文本：text-gray-100
副文本：text-gray-400 / text-gray-500
代码字体：JetBrains Mono (monospace)
正文字体：Inter
主色调：indigo-500 / purple-500 (渐变)
```

**禁止**：引入白色背景、Material Design 或任何"亮色"主题元素。

### 2.2 零成本视觉纪律（系统灵魂，不可妥协）

```javascript
// ✅ 必须：net_invested_capital 或 dynamic_cost_per_share 为负时，绿色加粗
const isNeg = val => parseFloat(val) < 0;

// 渲染持仓表格时
const nicHtml = isNeg(h.net_invested_capital)
  ? `<span class="text-green-400 font-bold">${fmtSigned(h.net_invested_capital)}</span>`
  : `<span class="text-gray-200">${fmt(h.net_invested_capital)}</span>`;

// ❌ 禁止：对负值使用红色（负数是零成本胜利，不是亏损警告）
// ❌ 禁止：省略负值的特殊高亮处理
```

### 2.3 数字显示规范

```javascript
// ✅ 金额：4 位小数，使用 zh-CN locale
n.toLocaleString('zh-CN', { minimumFractionDigits: 4, maximumFractionDigits: 4 })

// ✅ 负数显示：用减号 "−" (U+2212) 而非连字符 "-"
const fmtSigned = (val, dp=4) => {
  const n = parseFloat(val);
  const abs = Math.abs(n).toLocaleString('zh-CN', { minimumFractionDigits: dp, maximumFractionDigits: dp });
  return n < 0 ? `−${abs}` : abs;
};
```

### 2.4 表单联动规范

- 操作类型切换为 `DEPOSIT` / `WITHDRAW` 时，必须禁用（`disabled`）股票代码和股数字段
- 股票代码输入框必须实时 `toUpperCase()`
- 提交成功后必须重置表单并立即刷新资金池和持仓数据

### 2.5 API 调用规范

```javascript
// ✅ 所有数据刷新通过统一的 fetchAll() 调用
async function fetchAll() {
  await Promise.all([fetchPortfolio(), fetchHoldings()]);
}

// ✅ 自动轮询间隔：5 秒
setInterval(fetchAll, 5000);

// ✅ 连接状态指示灯：绿色脉冲 = 已连接，红色 = 断连
```

---

## 三、Git 提交规范

```
feat: 新功能
fix:  bug 修复
refactor: 重构（不改变行为）
docs: 文档更新（含 Decisions.md 更新）
```

---

## 四、禁止事项速查表

| 禁止 | 原因 |
|------|------|
| `net_invested_capital >= 0` 约束 | 破坏零成本体系 |
| `float` 参与金额计算 | 精度损失 |
| 清仓时不置 `dynamic_cost_per_share = None` | 除零崩溃 |
| 跨市场资金池混用 | 账务逻辑错误 |
| 在前端用红色显示负数净成本 | 误导用户（负数是胜利信号） |
| 在 `services.py` 抛 `HTTPException` | 违反分层原则 |
