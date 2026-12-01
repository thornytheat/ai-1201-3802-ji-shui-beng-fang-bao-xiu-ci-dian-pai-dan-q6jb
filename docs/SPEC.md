# 积水泵房报修词典派单的请求和发布契约

## dispatch 请求字段

| 字段 | 类型 | 样例 |
|---|---|---|
| `district` | 业务范围编码 | `west-gate` |
| `subject` | 稳定业务主体编码 | `preview-operator` |
| `text` | 查询原文，最多 1000 字符 | `ＷＧ－０４` |
| `at` | 含时区偏移的时间，仅值班回放使用 | `2030-06-05T14:00:00Z` |
| `request_id` | 当期幂等键，可选 | `desk-preview` |
| `conversation` | 同一通来电的补报线程键，可选 | `hotline-77` |
| `limit` | 1 到 30 条 | `3` |

`facts` 接受下表字段，数字必须有限，时间统一转为 UTC。`!` 或 `-` 可在单独的检索词前表示排除。普通查询的业务时点由服务器确定。

| 业务字段 | 类型 | 示例 |
|---|---|---|
| `catchment` | `text` | `"canal-west"` |
| `water_cm` | `number` | `38` |
| `minutes_left` | `number` | `34` |
| `blocked_access` | `flag` | `true` |

## 同通来电补报

热线坐席可在原报修上录入补报：携带相同 `conversation` 的后续请求按轮次继承已问清的检索词和 `facts`，补报里出现的字段覆盖旧值，仅补报水深时原地点、分区等已核实事实仍然有效，检索继续召回原泵房。补报中单独的 `!`/`-` 排除词会沿线程生效，同一通来电先确认后排除的泵房不得再进入候选。

沿用同一确认地点时班组可按原回执出车；补报出现指向另一座泵房的明确定位线索（继承定位与新定位解析出不同泵房）时不自动派单，动作回到 `ask-for-pump-location` 并在 `retrieval.locator_conflict` 列明冲突泵房，避免走错闸口。

补报后可派班组列表发生变化时，该线程此前的回执标记为失效，既不能再凭其读取，也不能再凭其 `confirm-gate` 签收；班组列表不变的纯水深补报不作废原回执。回执中的 `call_thread` 给出 `conversation`、轮次 `turn`、本轮 `crew_ids` 及本轮作废的 `superseded_receipts`。`GET /pump/calls/{conversation}?scope=west-gate` 按轮次回读同一通来电每条报修的派单结果和签收记录，主体或业务范围不匹配按未知线程处理。

## 状态与生效

`publication` 唯一标记一张变更单，`expected_cursor` 是发单时查询到的记录游标。`changes` 包含 `put` 和 `delete` 操作。`pump` 是主记录类型，属性明细可查看 `sample_data/pump-opening.json`。`alias` 指向主记录，`signal` 保存上游观测，`block` 保存独立运行禁用。一个变更单内同一记录只接受一次。非法普通录入按行隔离，破损停用命令使整张变更单回滚。

发布和代际切换串行提交。`generation` 表示被读到的目录，`cursor` 表示最近成功的目录写操作。切换旧代际时当前停用登记仍然生效。`valid_from` 包含起始时点，`valid_until` 到达即失效。读取方先锁定一个发布视图，再沿检索、资质判断、结果编排及回执写入传递版本。

## 结果

正常动作 `route-flood-call` 会返回 `dispatch_crews` 及入选来源。无法自动裁决时返回 `ask-for-pump-location`，`reasons` 按业务拒绝原因汇总。回执绑定主体、即时授权组和发布游标，重试相同幂等键可凭回执复现当期决策。`as_of` 为决策时点，`decision_window` 列明复核截止时点。授权变化、运行禁用生效或回执到期后，重新查询需要使用新的幂等键。

值班签收可调用 `POST /pump/receipts/{identity}/confirm-gate?scope=west-gate`，请求体为 `{"choice":"候选标识"}`。调用者须具备当期回执的主体和授权组。服务保存首次签收时间、回执版本及业务证据。
