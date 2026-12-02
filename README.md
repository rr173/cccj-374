# 编组交接服务（Train Consist Handover Service）

途中坏车把若干**带封签的货件**分装给新车的交接管理服务，并在交付后由货运财务
直接向**承运方**结算运费；调度员可发布点到点车次、为站内待装货件订舱，
遇停运或接续赶不上时自动改签。纯 Python 标准库实现，无第三方依赖，
提供 HTTP API、模拟回执/打款端、JSON 快照持久化与完整测试。

## 领域模型与核心不变量

| 概念 | 说明 |
| --- | --- |
| 运单 Waybill | 物流合同，**允许跨车**；交付按其名下原始货件身份（piece id + 封签号）判定 |
| 货件 Piece | 责任链最小单位，封签号在运单内唯一，身份永不因换挂改变 |
| 交接单 HandoverDoc | 一次换挂计划，逐件两阶段推进，允许部分完成后取消 |
| 保管状态 | `ON_CAR`（在车上）/ `AT_STATION`（站内待装）/ `DELIVERED`（终态） |
| 承运方 Carrier | 运费结算对象，交付前登记在车辆上 |
| 应付 Payable | 最终交付时按约定运费产生，**每件最多一笔** |
| 结算批次 SettlementBatch | 一次按承运方发起的结算，冻结打款与抵扣明细 |
| 车次 Train | 点到点车次：`SCHEDULED → DEPARTED → ARRIVED`，发车前可改点或取消（`CANCELLED`） |
| 订舱 Booking | 一件货从受理站到运单目的站的全程占位计划（`SCHEDULED`/`UNSCHEDULED`/`FULFILLED`） |
| 营业时刻 | 调度时钟，**整数分钟、单调不减**；每次调度写入都携带 |

**责任链不变量：**

1. 换挂必须明确旧车实际卸下哪些件、发往哪辆新车；建单时校验货件确在旧车上。
2. 两阶段转移：`ON_CAR → AT_STATION → ON_CAR(新车)`。
   **已卸到中转站但没确认上新车的件，任何列车都不能报到**（装车/交付均返回 409）。
3. 原车已完成交付的件不能换挂；`DELIVERED` 是终态，任何换挂/重复交付都不得冲销。
4. 交接单允许只完成部分。取消时：
   - 未卸件仍归旧车；
   - 已卸未装件**留站端待装，绝不回写为旧车仍载**；
   - 已装入新车的件责任随新车，取消不回滚。
5. 离线补传以 `report_id` 幂等：服务先接受的有效事实为准，重复补传回放首次响应
   （响应带 `"replayed": true"`）。持旧交接单报告**未被移走**的件仍受理；
   报告**已移走**的件返回 `409 CHAIN_OF_CUSTODY_CONFLICT`。
6. 所有外部设备确认只走**模拟回执网关**（`MockReceiptGateway`），不发起真实外部调用。

**调度订舱不变量：**

1. 每次调度写入都带**操作编号** `op_no` 与**当前营业时刻** `business_time`
   （整数分钟）：同号同内容重送返回原结果（`"replayed": true`），同号不同内容
   返回 `409 DISPATCH_OP_CONFLICT`；新操作的营业时刻不得倒退
   （`422 BUSINESS_TIME_REGRESS`）；无效操作不占用操作编号、不留部分状态。
2. 订舱只受理**无未完结交接单的站内待装货件**，目的站取自运单；确认须一次
   占住全程每段一个位置（容量以件计）。未来车次须尚未发车且计划出发不早于
   当前营业时刻，换车至少留 **15 分钟**，到达时限**含等号**。
3. 可行路线按**最早到达 → 段数最少 → 车次编号序列字典序**选择；无解时货件
   保持待安排（`UNSCHEDULED`），补开车次后可为同一订舱重试，
   **保留原时限及受理顺序**。
4. 在车次公布的出发时刻提交**实际装走清单**（可为空）：清单只能含该站实际
   待装、下一段已订该车次的货件；确认发车后清单**冻结**，装走件记在途，
   未装件留站。车辆仍在途时不能确认该车再次发车。
5. 到站报告实际到达时刻：中转件入站待装，**实际到达至少 15 分钟后才能接续**；
   到目的站的货件**留在该车上等原交付操作确认**，即使实际已晚于订舱时限。
   在途货件规划下一段时按**预计到达和当前营业时刻中的较晚值**计算接续；
   最终交付资格须来自**实际到达**（在途提前交付返回 `409 PIECE_IN_TRANSIT`）。
6. 营业时刻或车次状态变化使未走路线失效时：**仍可执行的订舱保留原位置**；
   受影响件释放全部未发车占位，按原受理顺序从实际所在站或在途车次到站点
   改订；改订须一次占齐余程，无解则待安排并显示实际位置，
   **不留半条路线的占位**。已发出的车次、实际在途及到站记录继续有效。
7. 订舱办理中的货件，普通交接单与旧设备补传**不能**把它移至其他车站或提前
   交付（`409 PIECE_IN_BOOKING`）；已经受理的旧报告可照常重送（幂等回放）。
   最终交付沿用现有载车、回执和运费规则；未参与订舱的货件仍照常办理。

**财务结算不变量：**

1. **最终交付后才产生应付**：有约定运费的货件按交付时实际载车登记的承运方计费；
   载车未登记承运方则拒绝该次交付（整批原子回滚，`CAR_NO_CARRIER`）。
   每件最多一笔应付，重复回执/补传不重复计费。
2. 约定运费为**单一币种、整数分**（服务级币种，默认 CNY）；交付前登记，交付后不可改。
3. 争议调减凭**争议处理编号**幂等：同编号同内容重送返回原结果，同编号改内容
   返回 `409 DISPUTE_CONFLICT`；每次指定减免金额，累计不得超过约定运费；
   调减可发生在打款前、待结果期间或已打款后，交付事实始终有效。
4. 结算按承运方发起：取当时全部未付款，**优先抵扣同一承运方的多付款**，
   双方各按最终交付的接受顺序使用（同次交付按货件 ID 排序）；
   抵扣后仍有剩余未付款才发起一笔打款；没有未付款不生成批次；
   全额抵扣直接结清本批、无需打款。每次抵扣同步计入两件货的已结算金额
   （未付方增加、多付方减少），批次明细可查明每笔抵扣的双方与金额。
5. 同一承运方一次只允许一个未决打款批次；批次发起时冻结明细，
   等待期间的新交付/调减进入后续结算，不改变在途批次；
   **打款成功才按原批次明细入账，失败则打款和抵扣均不入账**。
6. 发起结算使用业务编号 `request_no` 幂等：重复发起返回原批次或原处理结果，
   编号不得换用于其它承运方（`409 SETTLEMENT_REQUEST_CONFLICT`）。
7. 打款只走**模拟打款端**（`MockPaymentGateway`）：可按批次编号先确定成功/失败，
   再延迟、丢失或重复送达；同一批次不会重复打款、重复入账，
   已确定结果不可被矛盾结果覆盖。

**目的站提货不变量：**

1. 货代可在**首件承运交付前**为运单启用站端提货并一次性逐件登记初始收货人；
   启用后原承运交付照常确认、照常计费，货件进入目的站**待领库存**
   （`AWAITING_PICKUP`）；未启用的运单沿用原 `DELIVERED` 流程。
   实际尚未完成承运交付的件可以分配提货权，但不能备货或交出。
2. 每件未交出的货在任一时刻只有一名有权提货的人。收货人可把自己**当时有权**
   领取的若干件转授给另一人、可再转授；每次转授指定截止时刻，对每一件货都
   **不能越过转授人取得该件权利时的截止时刻**。有效期到截止时刻即结束，
   以服务端时钟为准。
3. 一笔撤回只针对本人发出的一笔授权（初始登记不可撤回）。撤回或到期使该授权
   下尚未交出的货失去下游权利，提货权**回到最近仍有效的上级**；已签收的件
   不受影响。
4. 站员按提货人建立本站备货单，只能含已在本站待领且该人有权领取的件；
   **建单整单成功或整单拒绝**，同件不得同时出现在两张未处理完的备货单中。
5. 可分批交出：每批先由提货人确认要领的件，站员按**同一备货单和同一清单**
   交出；核对这批件仍在此单备货且提货权**自备货以来连续有效**，合格才整批
   记为已交出（`PICKED_UP`）并逐件开具提货凭证。
6. 授权变化导致失权的备货件立即禁止交出、状态为**待退库**；重新获得权利也
   不能恢复旧单的交出资格，须由本站站员**实际退回**后才能再次备货。同单中
   权利未变的件仍可另行确认签收，也可退库。签收或退库后，该行的原确认不能
   再用于任何后续备货单。
7. 提货凭证逐件开具，关联**站点、提货人、货件、当时的授权来源（完整授权链）
   与原承运交付回执**。
8. 所有提货写入都带操作编号 `op_no`，按（身份作用域 + 身份 + 编号）幂等：
   同号同内容重送回放原结果（`"replayed": true`），同号改内容报
   `PICKUP_OP_CONFLICT`；无效操作不占用编号。并发备货、交出、撤权以服务
   接受次序串行化，绝不多交、漏退或重复计费。

## 持久化与重启恢复

`run_server.py` 默认把每次成功写操作后的完整状态快照写入 `handover-data.json`
（临时文件 + 原子替换）。进程重启后自动恢复，货运、结算与调度状态均可继续
查询和办理，包括**模拟打款端已确定结果、结算批次尚未入账**的中间态——恢复后
对未决批次调用 `POST /api/v1/settlement-batches/{id}/collect` 即可取得打款端
原结果并收尾；也包括**当前营业时刻、车次（含冻结的实际发车清单）、订舱与
调度操作编号幂等记录**——重启后可继续发车、到站、改签与交付。
`--data-file ""` 可退回纯内存模式。

## 运行与测试

```bash
# 启动 HTTP 服务（默认 127.0.0.1:8080，状态持久化到 handover-data.json）
python3 -I run_server.py --port 8080 --data-file handover-data.json

# 全量测试（155 个：责任链/财务/调度/目的站提货领域规则 + HTTP 端到端 + 并发与持久化恢复）
python3 -I -m unittest discover -s tests -t .

# 端到端冒烟脚本（同时是 API 用法示例，含完整财务结算流程）
python3 -I smoke_test.py

# 调度订舱端到端示例（发布车次 → 订舱 → 发车/到站 → 停运改签 → 交付）
python3 -I dispatch_smoke.py

# 目的站提货端到端示例（启用 → 交付入待领 → 转授 → 备货 → 确认 → 交出凭证 → 退库重备）
python3 -I pickup_smoke.py
```

> 所有写操作在同一把可重入锁内完成，可多线程并发调用；快照在锁内序列化。

## HTTP API（前缀 `/api/v1`）

司机类接口通过请求头 `X-Driver-Id` 传递司机身份（也支持 body 内 `driver_id`）。
错误响应统一为 `{"error": {"code", "message", "details?": "..."}}`，
HTTP 状态码：400 校验错误 / 401 缺司机身份 / 404 不存在 / 409 责任链或业务冲突 / 422 状态不允许。

### 主数据登记

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/stations` | 登记站点 `{code}` |
| POST | `/cars` | 登记车辆 `{code}` |
| POST | `/drivers` | 登记司机 `{name, car_id?}` |
| POST | `/drivers/{id}/car` | 调整司机值乘车辆 `{car_id?}` |
| POST | `/waybills` | 开运单 `{code, origin_station_id, destination_station_id}` |
| POST | `/pieces` | 登记封签货件并置于始发车上 `{waybill_id, seal_no, car_id}` |

### 交接单与作业报告

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/handover-docs` | 建交接单 `{station_id, to_car_id, piece_ids, from_car_id?}`；`from_car_id` 省略表示站端装车单 |
| GET | `/handover-docs/{id}` | 查询单据与逐件状态（PLANNED/UNLOADED/LOADED/CANCELLED） |
| POST | `/handover-docs/{id}/pickup` | 司机从站端领取交接单 |
| POST | `/handover-docs/{id}/unload` | 旧车报告实际卸下 `{piece_ids, report_id}`（仅旧车司机） |
| POST | `/handover-docs/{id}/load` | 新车确认装入 `{piece_ids, report_id}`（仅新车司机） |
| POST | `/handover-docs/{id}/cancel` | 部分/全部取消 `{reason?}` |
| POST | `/deliveries` | 司机报告货件已到目的站交付 `{piece_ids, report_id, station_id?}`；有约定运费的件在此计费 |

### 货运财务

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/carriers` | 登记承运方 `{code, name?}` |
| GET | `/carriers/{id}` | 承运方汇总：未付/多付总额、未决批次 |
| POST | `/cars/{id}/carrier` | 交付前为车辆登记承运方 `{carrier_id}`（null 解除） |
| POST | `/pieces/{id}/freight` | 交付前登记约定运费 `{amount}`（整数分） |
| POST | `/pieces/{id}/reductions` | 争议调减 `{dispute_no, amount}`（幂等；同号改内容 409） |
| GET | `/pieces/{id}/payable` | 单件：约定金额/调减后运费/已结算/剩余应付或多付/调减明细 |
| GET | `/carriers/{id}/payables` | 承运方全部应付明细（按交付接受顺序） |
| POST | `/carriers/{id}/settlements` | 发起结算 `{request_no}`（幂等；无未付款不生成批次） |
| GET | `/carriers/{id}/settlement-batches` | 该承运方全部批次 |
| GET | `/settlement-batches/{id}` | 批次状态与逐笔明细（打款 payments + 抵扣 offsets） |
| POST | `/settlement-batches/{id}/payment-result` | 模拟打款结果送达 `{result: success\|failure}`（重复送达幂等，矛盾 409） |
| POST | `/settlement-batches/{id}/collect` | 主动向打款端取结果收尾（通知丢失/重启恢复场景） |
| POST | `/mock-payments` | 模拟打款端：按批次编号先确定结果 `{batch_no, outcome}` |
| GET | `/mock-payments/{batch_no}` | 打款端记录：打款请求与已确定结果 |

### 查询（分别回答三个不同问题）

| 方法 | 路径 | 回答的问题 |
| --- | --- | --- |
| GET | `/waybills/{id}/status` | 运单**还差哪些件**（outstanding_piece_ids + 逐件责任状态） |
| GET | `/stations/{id}/pending` | **站内待装**：已卸未上新车的货件 |
| GET | `/drivers/{id}/deliverable` | 司机**还可以交付哪些件**（当前值乘车实际在载的未交付件） |
| GET | `/pieces/{id}/trace` | 货件完整责任链事件流（追加写、不可变） |
| GET | `/receipts` | 模拟回执留档 |

### 调度订舱（前缀 `/api/v1/dispatch`）

所有写操作都必须携带 `op_no`（操作编号，幂等）与 `business_time`
（当前营业时刻，整数分钟、不得倒退）；写响应附带本次触发的自动改签结果
（`rebooking`）与生效后的营业时刻。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/dispatch/trains` | 发布点到点车次 `{op_no, business_time, train_no, car_id, origin_station_id, dest_station_id, planned_departure, planned_arrival, capacity}` |
| POST | `/dispatch/trains/{id}/reschedule` | 发车前改发到时间 `{op_no, business_time, planned_departure, planned_arrival}` |
| POST | `/dispatch/trains/{id}/cancel` | 发车前取消（停运）`{op_no, business_time}` |
| POST | `/dispatch/trains/{id}/depart` | 公布时刻提交实际装走清单并确认发车 `{op_no, business_time, piece_ids}`（可为空，确认后冻结） |
| POST | `/dispatch/trains/{id}/arrive` | 报告实际到达时刻 `{op_no, business_time, actual_arrival}` |
| POST | `/dispatch/bookings` | 订舱 `{op_no, business_time, piece_id, latest_arrival}`；目的站取自运单，无解保持待安排 |
| POST | `/dispatch/bookings/{id}/retry` | 为待安排的同一订舱重试 `{op_no, business_time}`（保留原时限及受理顺序） |
| GET | `/dispatch/trains` | 全部车次（含余量 occupied/remaining） |
| GET | `/dispatch/trains/{id}` | 单车次：余量、实际发车清单 manifest、占位明细 |
| GET | `/dispatch/bookings/{id}` | 订舱详情：状态、逐段路线、时限与受理顺序 |
| GET | `/dispatch/pieces/{id}` | 货件调度视图：实际位置、已走车次、余程及等待原因 |
| GET | `/dispatch/status` | 当前营业时刻与调度概览（含待安排订舱） |

**调度典型流程**

```text
登记站点/车辆/运单/货件 →（既有交接流程卸到站内待装）
  → 发布车次 → 订舱（占住全程每段一个位置；无解则待安排，补车后 retry）
  → 公布时刻确认发车（实际装走清单，冻结）→ 报告实际到达
  →（中转件入站待装，15 分钟后接续；目的站件留车上）
  → 原交付操作确认（沿用载车/回执/运费规则）
停运/改点/营业时刻推进 → 未走路线自动重验证：可执行的保留原位，
受影响件按受理顺序改订，无解转待安排（可补车后再 retry）
```

### 目的站提货（前缀 `/api/v1`）

三类模拟身份分别通过请求头传递（也支持 body 内同名字段）：
货代 `X-Forwarder-Id`、收货方（提货人）`X-Consignee-Id`、站员 `X-Staff-Id`。
所有写操作都必须携带 `op_no`（操作编号，幂等）；同号同内容重送回放原结果，
同号改内容返回 `409 PICKUP_OP_CONFLICT`。截止时刻 `deadline` 为服务端时钟
（Unix 秒），可通过 `GET /pickup/server-time` 获取当前服务端时刻。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/forwarders` | 登记货代 `{code, name?}` |
| POST | `/consignees` | 登记收货方/提货人 `{code, name?}` |
| POST | `/station-staff` | 登记站员（归属固定站点）`{code, station_id, name?}` |
| POST | `/waybills/{id}/pickup-enable` | 货代首件交付前启用站端提货 `{op_no, assignments: {piece_id: consignee_id}}`（须逐件登记全部货件） |
| POST | `/pickup-grants` | 提货权转授 `{op_no, piece_ids, to_consignee_id, deadline}`（提货人身份） |
| POST | `/pickup-grants/{auth_id}/revoke` | 撤回本人发出的一笔授权 `{op_no}`（提货人身份） |
| POST | `/prep-orders` | 站员按提货人建备货单 `{op_no, consignee_id, piece_ids}`（整单原子、同件互斥） |
| GET | `/prep-orders/{id}` | 备货单详情与逐行状态（PREPARED/CONFIRMED/PENDING_RETURN/HANDED/RETURNED） |
| POST | `/prep-orders/{id}/confirm` | 提货人确认本批要领的件 `{op_no, piece_ids}`（可分批） |
| POST | `/prep-orders/{id}/handover` | 站员按同一确认清单交出 `{op_no, confirmation_id}`，逐件开凭证 |
| POST | `/prep-orders/{id}/return` | 站员实际退回备货件 `{op_no, piece_ids, reason?}` |
| GET | `/stations/{id}/pickup-inventory` | 站员查本站待领库存与备货进度（在库/备货/待退库/已交出） |
| GET | `/stations/{id}/pickup-vouchers` | 站员查本站开出的全部提货凭证 |
| GET | `/consignees/{id}/pickup-pieces` | 收货方查本人当前有权领取的件 |
| GET | `/consignees/{id}/prep-orders` | 收货方查本人的备货单 |
| GET | `/consignees/{id}/vouchers` | 收货方查本人的签收凭证 |
| GET | `/pickup-vouchers/{voucher_no}` | 按凭证号查询逐件可追溯凭证 |
| GET | `/pieces/{id}/pickup` | 单件提货视图：当前权利人、完整授权链、备货行状态、承运回执与凭证 |
| GET | `/pickup/server-time` | 当前服务端时钟（截止时刻判定基准） |

> 开运单时可带 `forwarder_id` 关联办理货代；服务据此核对货代与运单的对应关系，
> 站员核对与站点的归属，提货人核对与备货单/确认的对应关系。

**提货凭证（voucher）字段：** `voucher_no`（即模拟回执号）、`station_id`、
`consignee_id`、`piece_id`、`waybill_id`、`grant_id`/`auth_id`、
`grant_chain`（根授权 → 当前授权的完整来源快照）、`delivery_receipt_no`
与 `delivery_report_id`（原承运交付回执/报告）、`order_id`/`line_id`、
`handover_op_no`、`issued_at`。

**目的站提货典型流程**

```text
登记货代/收货人/站员 → 开运单（关联货代）→ 登记货件
  → 首件承运交付前启用站端提货并登记初始收货人
  → 原承运交付（照常回执与计费）→ 货件入目的站待领库存 AWAITING_PICKUP
  →（可选）收货人转授/再转授，或撤回/到期回权
  → 站员按提货人建备货单 → 提货人分批确认 → 站员核对权利连续有效后交出
  → 逐件开具提货凭证，货件终态 PICKED_UP
失权备货件 → 待退库（禁止交出）→ 站员实际退回 → 才能再次备货
```

## 财务结算典型流程

```text
登记承运方 → 车辆挂承运方 → 货件登记约定运费 → 最终交付（产生应付）
  → 争议调减（可选，任意时点） → 发起结算（抵扣多付 → 剩余打款）
  → 打款端确定结果 → 回调送达 / collect 收尾 → 入账
```

* 打款成功：批次 `PAID`，打款与抵扣按发起时冻结的明细入账；
* 打款失败：批次 `FAILED`，均不入账，可重新发起结算（新 `request_no`）；
* 已打款后调减 → 产生多付款，进入该承运方后续结算抵扣未付款。

## 典型冲突场景与返回码

| 场景 | 错误码 |
| --- | --- |
| 已交付件再建换挂单 / 再报卸车装车 | `PIECE_ALREADY_DELIVERED` (409) |
| 报告不在本车的件（含已卸站端件被列车报到） | `PIECE_NOT_ON_DRIVER_CAR` / `PIECE_NOT_AT_STATION` (409) |
| 持旧单报告已装到新车的件 | `PIECE_ALREADY_LOADED` (409) |
| 货件已挂在另一张未完结交接单上 | `PIECE_ALREADY_PLANNED` (409) |
| 司机不值乘报告涉及的车辆 | `DRIVER_CAR_MISMATCH` (409) |
| 对已完结/取消单据继续报告 | `DOC_NOT_OPEN` (422) |
| 补传缺少 report_id | `VALIDATION_ERROR` (400) |
| 有约定运费的件交付时载车未登记承运方 | `CAR_NO_CARRIER` (422) |
| 争议编号改内容重送 | `DISPUTE_CONFLICT` (409) |
| 累计调减超过约定运费 | `REDUCTION_EXCEEDS_AGREED` (422) |
| 未交付/无应付的件调减 | `PAYABLE_NOT_FOUND` (404) |
| 结算业务编号换用于其它承运方 | `SETTLEMENT_REQUEST_CONFLICT` (409) |
| 承运方已有未决打款批次 | `CARRIER_BATCH_PENDING` (409) |
| 送达结果与打款端已确定结果矛盾 | `PAYMENT_RESULT_CONFLICT` (409) |
| 打款端尚未确定结果就送达回调 | `PAYMENT_OUTCOME_UNKNOWN` (422) |
| 调度操作编号换用于其它内容 | `DISPATCH_OP_CONFLICT` (409) |
| 营业时刻倒退 / 计划出发早于营业时刻 | `BUSINESS_TIME_REGRESS` / `DEPARTURE_IN_PAST` (422) |
| 未到公布出发时刻确认发车 | `TRAIN_NOT_DUE` (422) |
| 已发车/取消车次再改点、取消或发车 | `TRAIN_NOT_SCHEDULED` (422) |
| 车辆仍在途又确认该车发车 | `CAR_IN_TRANSIT` (409) |
| 装走清单含未订该车次/不在站待装的件 | `PIECE_NOT_BOOKED_ON_TRAIN` / `PIECE_NOT_AT_STATION` (409) |
| 订舱办理中的件被交接单移动 | `PIECE_IN_BOOKING` (409) |
| 在途货件提前交付（未经实际到达） | `PIECE_IN_TRANSIT` (409) |
| 对非待安排订舱重试 | `BOOKING_NOT_PENDING` (422) |
| 货代与运单不匹配 / 站员与站点不匹配 / 提货人与备货单不匹配 | `FORWARDER_WAYBILL_MISMATCH` / `STAFF_STATION_MISMATCH` / `CONSIGNEE_ORDER_MISMATCH` (409) |
| 首件已承运交付才启用提货 / 重复启用 | `PICKUP_ENABLE_TOO_LATE` / `PICKUP_ALREADY_ENABLED` (422) |
| 启用时未逐件登记全部初始收货人 | `INITIAL_CONSIGNEE_MISMATCH` (400) |
| 非当前权利人转授 / 备货给无权提货人 | `NOT_RIGHT_HOLDER` (409) |
| 转授截止时刻越过上级授权截止 | `DEADLINE_EXCEEDS_GRANT` (422) |
| 撤回非本人发出/已失效/根授权 | `GRANT_OWNER_MISMATCH` (409) / `GRANT_NOT_ACTIVE` (422) / `ROOT_GRANT_NOT_REVOCABLE` (422) |
| 货件不在本站待领库存，不能备货 | `PIECE_NOT_PICKABLE` (409) |
| 同件已在未处理完的备货单中 | `PIECE_ALREADY_PREPPED` (409) |
| 备货/确认后提货权变化，禁止交出 | `PICKUP_RIGHT_LAPSED` (409) |
| 失权待退库件不能确认 / 原确认已不可用 | `LINE_PENDING_RETURN` (409) / `CONFIRMATION_NOT_USABLE` (409) |
| 提货操作编号换用于其它内容 | `PICKUP_OP_CONFLICT` (409) |
| 缺货代/提货人/站员身份 | `FORWARDER_REQUIRED` / `CONSIGNEE_REQUIRED` / `STAFF_REQUIRED` (401) |

## 目录结构

```
handover/
  errors.py       # 业务错误与稳定错误码
  models.py       # 枚举与领域模型（货件/运单/交接单/责任事件）
  dispatch.py     # 调度模型（车次/订舱/路段）与纯函数路线搜索
  pickup.py       # 目的站提货：授权链/转授撤回/备货单/确认/逐件提货凭证
  receipts.py     # 模拟回执网关（无外部调用）
  finance.py      # 财务台账：承运方/应付/争议调减/结算批次与抵扣
  payments.py     # 模拟打款端：按批次编号确定结果，幂等不重复打款
  persistence.py  # JSON 快照持久化（原子写盘，重启恢复）
  service.py      # 核心状态机：责任链 + 调度 + 提货 + 财务封装 + 持久化钩子
  httpapi.py      # HTTP 薄适配层（标准库 ThreadingHTTPServer）
tests/
  test_service.py        # 责任链领域规则测试
  test_finance.py        # 财务领域规则测试（计费/调减/抵扣/批次状态机）
  test_dispatch.py       # 调度领域规则测试（车次/订舱/发改到/改签/幂等/恢复）
  test_pickup.py         # 目的站提货领域规则（启用/授权链/备货/交出/退库/幂等/查询）
  test_pickup_concurrency.py  # 提货并发串行化与重启恢复（不多交/不漏退/不重复计费）
  test_http.py           # 交接 HTTP 端到端测试（真实 socket）
  test_finance_http.py   # 财务 HTTP 端到端测试
  test_dispatch_http.py  # 调度 HTTP 端到端测试
  test_pickup_http.py    # 目的站提货 HTTP 端到端测试（含跨重启继续办理）
  test_persistence.py    # 重启恢复测试（含打款端已定、未入账中间态）
run_server.py        # 服务启动入口（--data-file 控制持久化）
smoke_test.py        # 端到端冒烟脚本 / API 示例（含财务全流程）
dispatch_smoke.py    # 调度订舱端到端示例（含停运改签与重试）
pickup_smoke.py      # 目的站提货端到端示例（启用/转授/备货/交出凭证/退库重备）
```
