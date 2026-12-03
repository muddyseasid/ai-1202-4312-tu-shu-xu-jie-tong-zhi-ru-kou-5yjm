# 图书续借通知入口接口与数据说明

图书续借运营员查询公共图书读者续借提醒时，使用 `POST /api/route-renewal`。可以在调用之前查看 `GET /healthz` 和 `GET /routes`。

## 查询契约

```json
{
  "at": 1796176800,
  "request": "replay-normal",
  "query": "看 还能借",
  "facts": {
    "reader": "card-00912",
    "branch": "junior",
    "renewals_left": 2,
    "mode": "email",
    "exclude_group": "reminder"
  },
  "limit": 6
}
```

`request` 是同一身份下的幂等键。`at` 使用 UTC Unix 秒，省略时取当前时间。`limit` 范围为 1 至 20。已验证身份可通过 `follows` 指向自己的上一条请求，查询词「还有呢」会沿用原问题，并读取当前词典、目录与授权。相同请求键不能用于不同的输入。批量查询发送到 `POST /api/route-renewal/batch`，请求体为 `{"queries":[...]}`，最多 24 条，整批使用同一个发布版号。

| 请求字段 | JSON 类型 | 示例 |
|---|---|---|
| `reader` | 字符串 | `"card-00912"` |
| `branch` | 字符串 | `"junior"` |
| `renewals_left` | 整数 | `2` |
| `mode` | 字符串 | `"email"` |
| `exclude_group` | 字符串 | `"reminder"` |

查询也接受 ` 分馆=值`，可直接提供 `branch`。同一字段在两处给值时必须一致。

## 写入和发布

| 路由 | 关键字段 | 处理 |
|---|---|---|
| `POST /api/import` | `batch`, `rows` | 暂存待发布记录，返回通过数与隔离行。 |
| `POST /api/publish` | `expected`, `batch` 或 `aliases` | 对发布头做版本比较，生成新快照。 |
| `POST /api/rollback` | `expected`, `target` | 保留持续撤回标记与缩小后的授权范围。 |
| `POST /api/signals` | `event`, `target`, `kind`, `revision`, `at`, `data` | 按目标修订号写入实时事件，重试使用原事件键。 |
| `GET /api/state` | 操作员身份 | 查看版本历史和近期响应汇总。 |

发布响应的 `impact` 下用 `renewal_strata` 展示本版业务目录。运行状态的 `traffic.renewal_stream` 汇总近期查询中实际出具的结果和拒绝原因。

来源行具有 `key`、`revision`、`label`、`body`、`market`、`group`、`opens`、`closes`、`audience`、`tags` 和领域专用的 `fields`。词典条目包括 `term`、`target`、`locale`、`from`、`until` 与 `priority`。增量撤单只提交 `key`、`revision` 和 `withdraw: true`。时间窗口采用左闭右开。

## 检索与响应

本服务使用 `稀有词匹配与查询覆盖` 文本检索和 `anchor` 辅助路径。每路先确定名次，再加总 `1 / (28 + rank)`。无权限和已停用记录不进入倒排集合。授权变动以当前时间和请求时间中较晚的时间核验，特征观测仍读取请求时点。每个返回结果附业务判定理由、来源和对象修订号。`metrics.considered` 等于 `eligible + withheld`，`rendered` 受结果数量上限约束。

`status=insufficient_evidence` 表示没有可返回的业务结果。常见请求错误包括 `OBJECT_REQUIRED`、`REQUEST_ID_CONFLICT`、`EDITION_ADVANCED`。写请求和读取发布状态要求配置的操作员令牌，匿名查询只能使用读者权限，不能承接其他查询的会话上下文。

## 计划级分配失配保护

续借入口的分派以**生效目录中同一计划**（`fields.campaign` 相同且 `age_band` 属于 `all` 或读者 `branch`）的全部模板为样本口径，而不是只看本次查询召回的模板：

- 每条曝光按 `data.receipt` 去重；同一回执的事件重试（复用事件键）或换事件键的重复上报都只保留**最早**的曝光时刻，不新增样本、不刷新曝光时间。
- 样本按曝光年龄做指数时效加权，半衰期为计划 `horizon` 的一半；年龄落在半开窗口 `[0, horizon)` 之外的样本不计入。近期持续偏流因此能在样本量尚小时主导裁决，而陈旧偏流不会误停辅助通道。
- 加权计数向计划份额（`basis_points/10000`）做 Dirichlet 平滑收缩，先验强度取计划 `min_events`，小样本波动被拉回计划分布。
- 仅当去重回执数不少于 `min_events`、份额合法且平滑后的失配统计量不低于 `srm_threshold`（随附计划为 4 条、3.84）时，才判定 `SRM_BREAKER_OPEN` 并回到 `standard` 标准入口；否则维持桶位常规分派（`RENEWAL_ASSIGNED`）。
- 稀有词只召回部分模板时裁决照常运行：确认偏流而标准模板未被召回时，从当前生效目录解析一条对该读者可见的标准臂模板补入结果（行来源标记为 `plan-catalog`，细节 `plan_resolved=true`）；未确认偏流时交付本次实际召回的入口。

结果行 `details` 增加 `mismatch_state`（`no_samples`/`evidence_warming`/`smoothed_within_tolerance`/`confirmed_bias`）、`sample_ratio_chi_square`（平滑加时效后的裁决统计量）、`raw_sample_ratio_chi_square`（原始计数卡方）、`plan_campaign`、`plan_sample_receipts`、`effective_exposures`、`recency_weighted_counts`、`smoothed_counts`、`sample_at_range`、`partial_recall` 与 `plan_resolved`；`business_result` 与 `business_checks.notice_cohort.allocation_guard` 同步给出守卫状态。
