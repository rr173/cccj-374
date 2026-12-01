# 编组交接服务（Train Consist Handover Service）

途中坏车把若干**带封签的货件**分装给新车的交接管理服务。纯 Python 标准库实现，
无第三方依赖，提供 HTTP API、模拟回执与完整测试。

## 领域模型与核心不变量

| 概念 | 说明 |
| --- | --- |
| 运单 Waybill | 物流合同，**允许跨车**；交付按其名下原始货件身份（piece id + 封签号）判定 |
| 货件 Piece | 责任链最小单位，封签号在运单内唯一，身份永不因换挂改变 |
| 交接单 HandoverDoc | 一次换挂计划，逐件两阶段推进，允许部分完成后取消 |
| 保管状态 | `ON_CAR`（在车上）/ `AT_STATION`（站内待装）/ `DELIVERED`（终态） |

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
   （响应带 `"replayed": true`）。持旧交接单报告**未被移走**的件仍受理；
   报告**已移走**的件返回 `409 CHAIN_OF_CUSTODY_CONFLICT`。
6. 所有外部设备确认只走**模拟回执网关**（`MockReceiptGateway`），不发起真实外部调用。

## 运行与测试

```bash
# 启动 HTTP 服务（默认 127.0.0.1:8080）
python3 -I run_server.py --port 8080

# 全量测试（17 个领域规则测试 + 7 个 HTTP 端到端测试）
python3 -I -m unittest discover -s tests -t .

# 端到端冒烟脚本（同时是 API 用法示例）
python3 -I smoke_test.py
```

> 内存存储，重启即清空；所有写操作在同一把可重入锁内完成，可多线程并发调用。

## HTTP API（前缀 `/api/v1`）

司机类接口通过请求头 `X-Driver-Id` 传递司机身份（也支持 body 内 `driver_id`）。
错误响应统一为 `{"error": {"code", "message", "details?": "..."}}`，
HTTP 状态码：400 校验错误 / 401 缺司机身份 / 404 不存在 / 409 责任链冲突 / 422 状态不允许。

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
| POST | `/deliveries` | 司机报告货件已到目的站交付 `{piece_ids, report_id, station_id?}` |

### 查询（分别回答三个不同问题）

| 方法 | 路径 | 回答的问题 |
| --- | --- | --- |
| GET | `/waybills/{id}/status` | 运单**还差哪些件**（outstanding_piece_ids + 逐件责任状态） |
| GET | `/stations/{id}/pending` | **站内待装**：已卸未上新车的货件 |
| GET | `/drivers/{id}/deliverable` | 司机**还可以交付哪些件**（当前值乘车实际在载的未交付件） |
| GET | `/pieces/{id}/trace` | 货件完整责任链事件流（追加写、不可变） |
| GET | `/receipts` | 模拟回执留档 |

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

## 目录结构

```
handover/
  errors.py    # 业务错误与稳定错误码
  models.py    # 枚举与领域模型（货件/运单/交接单/责任事件）
  receipts.py  # 模拟回执网关（无外部调用）
  service.py   # 核心状态机：全部责任链规则与幂等补传
  httpapi.py   # HTTP 薄适配层（标准库 ThreadingHTTPServer）
tests/
  test_service.py  # 领域规则单元测试（17 个）
  test_http.py     # HTTP 端到端测试（7 个，真实 socket）
run_server.py      # 服务启动入口
smoke_test.py      # 端到端冒烟脚本 / API 示例
```
