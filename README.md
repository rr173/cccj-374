# 编组交接服务（Train Consist Handover Service）

途中坏车把若干**带封签的货件**分装给新车的交接管理服务，并在交付后由货运财务
直接向**承运方**结算运费。纯 Python 标准库实现，无第三方依赖，提供 HTTP API、
模拟回执/打款端、JSON 快照持久化与完整测试。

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

## 持久化与重启恢复

`run_server.py` 默认把每次成功写操作后的完整状态快照写入 `handover-data.json`
（临时文件 + 原子替换）。进程重启后自动恢复，货运与结算状态均可继续查询和办理，
包括**模拟打款端已确定结果、结算批次尚未入账**的中间态——恢复后对未决批次调用
`POST /api/v1/settlement-batches/{id}/collect` 即可取得打款端原结果并收尾。
`--data-file ""` 可退回纯内存模式。

## 运行与测试

```bash
# 启动 HTTP 服务（默认 127.0.0.1:8080，状态持久化到 handover-data.json）
python3 -I run_server.py --port 8080 --data-file handover-data.json

# 全量测试（62 个：责任链/财务领域规则 + HTTP 端到端 + 持久化恢复）
python3 -I -m unittest discover -s tests -t .

# 端到端冒烟脚本（同时是 API 用法示例，含完整财务结算流程）
python3 -I smoke_test.py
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

## 目录结构

```
handover/
  errors.py       # 业务错误与稳定错误码
  models.py       # 枚举与领域模型（货件/运单/交接单/责任事件）
  receipts.py     # 模拟回执网关（无外部调用）
  finance.py      # 财务台账：承运方/应付/争议调减/结算批次与抵扣
  payments.py     # 模拟打款端：按批次编号确定结果，幂等不重复打款
  persistence.py  # JSON 快照持久化（原子写盘，重启恢复）
  service.py      # 核心状态机：责任链规则 + 财务封装 + 持久化钩子
  httpapi.py      # HTTP 薄适配层（标准库 ThreadingHTTPServer）
tests/
  test_service.py      # 责任链领域规则测试
  test_finance.py      # 财务领域规则测试（计费/调减/抵扣/批次状态机）
  test_http.py         # 交接 HTTP 端到端测试（真实 socket）
  test_finance_http.py # 财务 HTTP 端到端测试
  test_persistence.py  # 重启恢复测试（含打款端已定、未入账中间态）
run_server.py      # 服务启动入口（--data-file 控制持久化）
smoke_test.py      # 端到端冒烟脚本 / API 示例（含财务全流程）
```
