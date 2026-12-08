# 模型报价、人民币上界与费用证据

`stock_workbench.price_policy` 仅验证受信任部署配置并计算精确费用上界。它不会查询报价、购买权限、调用模型或外汇服务，也不会修改预算账本。自定义网关的供应商、模型及实际价格尚未核实，不能把示例配置或调用方愿意支付的预算当成已确认价格。

## 配置及证据流程

1. 部署负责人确认网关实际使用的 `provider` 和 `model_alias`，取得可追溯的公开报价 URL，记录采集时刻和明确有效区间。别名必须绑定已验收的执行配置；浏览器和 Agent 不得自行提交或覆盖模型、费率及汇率。
2. 明确计费单位为每一百万 token（`quoted_unit: "1m"`），将输入、输出价格分别记录为十进制字符串。不得将每千 token 价格直接填入。所有必收费用、税费、最低收费和服务附加费必须已被保守包含在适用费率中；无法用该模型覆盖的收费方式不支持，不能据此声称有完整费用上界。
3. USD 报价必须另外记录 USD→CNY 汇率、来源 URL、采集时刻及明确有效区间。`rate_to_cny` 必须是结算保证值或已确认的保守上界；单一历史现货汇率不保证未来人民币支出上界。价格和汇率必须在计算时都有效。CNY 报价使用币种恒等转换 1，不允许附加或猜测外汇数据。
4. 调用 `quote_cost_upper()` 时明确每次请求的输入和输出 token 上限，以及最多请求次数。执行网关必须实际执行这些限制，并使用相同供应商、模型及适用费率。重试、多轮 Agent、重复输入均消耗请求额度；换模型、到期或扩大任一边界需要重新报价和预算准入。
5. 生成模型核查报价前，将已归档的报价原件 SHA-256 填入 `source_sha256`。USD 计价还需填写 `fx.source_sha256`。核查连接器重算 `pricing_quote` 并检查有效期、模型策略摘要与四次请求上限，随后把报价和执行绑定与预留编号原子写入账本。调用时将 `quote_cost_upper()` 的完整结果传给 `submit` 或 `submit_daily` 的 `pricing_quote` 参数。账本记录原件摘要，原件由部署方归档。
6. 只有权威计费账单/网关账务记录可以触发实际费用对账。不得以 Agent 自报的 token 或费用直接扣费；实际费用超过已预留上界时必须拒绝自动结算并核查证据，不能静默扩大上界或产生负数退款。此模块只计算预留报价，没有实际扣费接口。

## 合同规则

- `validate_price_policy(payload, *, as_of)` 返回独立的规范化字典。`as_of` 必须为带时区的 `datetime`；来源时刻为带时区的 ISO 字符串，规范化为 UTC。有效区间是 `[valid_from, valid_until)`，采集时刻不得晚于 `as_of`，没有截止时刻、尚未生效或已经到期的报价全部拒绝。
- 价格接受有限非负十进制字符串，最多 12 位整数和 12 位小数，不接受浮点数、布尔值、负数、指数写法、NaN 或 Infinity。USD 汇率使用同样精度规则且必须严格为正。
- 输入或输出费率为零时必须提供 `zero_rate_reason`，说明同一报价源明确记载的零费率及适用条件。缺数据、未知模型、未配置供应商、猜测缓存命中或未确认赠送额度都不能按免费处理。
- 来源 URL 只接受 HTTPS，不允许用户名/密码、fragment、常见令牌或签名查询字段；普通公开参数（例如 `?model=example-model&currency=USD`）可以保留。异常不回显 URL。部署方不得将任何秘密嵌入路径或伪装成普通参数，URL 校验不能证明任意文本均不含秘密。
- 未知字段会被拒绝，`upper_cny`、`budget_cny`、调用方额度或 Agent usage 不是合法报价字段。
- `max_input_tokens` 和 `max_output_tokens` 均为每次请求的整数上限，范围 `1..1,000,000`；`max_requests` 为 `1..16`，默认 1。布尔值不是整数上限。
- 计算使用固定高精度 Decimal，不受调用方 Decimal 精度影响。人民币仅在最终求和、乘请求次数和汇率后，以 `ROUND_CEILING` 向上取整至六位小数。返回金额是 JSON 可保存的字符串，不是浮点数。
- `validate_cost_quote()` 重算准备入账的报价，检查原件摘要和所有计算字段。实际提交时使用服务器时间复核报价及汇率有效期。重新确定报价后，使用新的申请键。旧任务仍可按原键刷新结果。

计算公式：

```text
upper_quote = (input_per_million × max_input_tokens
             + output_per_million × max_output_tokens) × max_requests / 1,000,000
upper_cny = ceil_to_6_decimal_places(upper_quote × rate_to_cny)
```

## 纯测试示例（不是真实报价）

以下 `source.example` 和 `fixture-gateway` 都是示例标识，不代表已取得任何服务报价或模型授权。

```python
from datetime import datetime
from stock_workbench.price_policy import quote_cost_upper

policy = {
    "schema_version": "stock-price-policy.v1",
    "policy_id": "fixture-20261126",
    "provider": "fixture-gateway",
    "model_alias": "fixture-model",
    "source_url": "https://source.example/pricing?model=fixture-model",
    "captured_at": "2026-11-26T08:00:00+08:00",
    "valid_from": "2026-11-26T00:00:00+08:00",
    "valid_until": "2026-11-27T00:00:00+08:00",
    "currency": "USD",
    "quoted_unit": "1m",
    "input_per_million": "2.5",
    "output_per_million": "10",
    "fx": {
        "rate_to_cny": "7.2",
        "source_url": "https://source.example/fx/USD-CNY",
        "captured_at": "2026-11-26T08:00:00+08:00",
        "valid_from": "2026-11-26T00:00:00+08:00",
        "valid_until": "2026-11-27T00:00:00+08:00",
    },
}
quote = quote_cost_upper(
    policy, max_input_tokens=10_000, max_output_tokens=2_000, max_requests=3,
    as_of=datetime.fromisoformat("2026-11-26T12:00:00+08:00"),
)
assert quote["upper_cny"] == "0.972000"
```

接口返回 `{"upper_cny": "0.972000", "policy_sha256": "...", "pricing_evidence": {...}}`。调用方应原样保存证据对象并在准入前重新验证有效性；本模块没有创建预留或释放预留的副作用。

## 登记已发生的数据费用

使用工作台的配置运行 `python -m stock_workbench init-db`，创建费用证据表。旧记录继续计入预算，历史缺少凭据的记录在账本中显示 `evidence: null`。从 `/api/v1/me` 取得自己的 owner 标识后，在本机登记已确认、已发生的实际扣款。

```powershell
python -m stock_workbench record-data-expense OWNER expense.json receipt.pdf
python -m stock_workbench cost-ledger OWNER --month 2026-11
```

清单包含 `schema_version`（`stock-data-expense.v1`）、`vendor`、`expense_ref`、带时区的 `occurred_at`、`currency`、原币种金额 `amount`、实际扣款人民币金额 `actual_cny` 和 `receipt_sha256`。金额写为十进制字符串。人民币原额与实际扣款相等。美元费用另外填写 `fx.rate_to_cny` 和 `fx.source_sha256`，并通过 `--fx-receipt` 提供换汇或结算凭据。按凭据填写 `fx.settlement_fee_cny`，默认 0。原币乘汇率再加手续费，按 `fx.cny_decimal_places` 以四舍五入核对人民币扣款，默认两位，支持两到六位。

命令校验凭据字节并保存摘要。供应商和支出编号共同识别一笔费用，同一内容可重放，冲突会被拒绝。支出按 `occurred_at` 对应的北京时间月份入账，账本保留超过 300 元的实际支出并暂停该月新增预留。凭据原件留在本地存档。此命令只登记支出。
