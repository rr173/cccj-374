"""HTTP 适配层。

薄封装：路由 + JSON 编解码 + 错误码到 HTTP 状态码的映射，
所有业务判断都在 :class:`handover.service.HandoverService` 内。

司机身份通过 ``X-Driver-Id`` 请求头传递；离线设备补传时携带同一个
``report_id`` 即可拿到首次受理的事实响应。
"""

from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

from .errors import HandoverError
from .persistence import JsonFileStore
from .service import HandoverService


class _Route:
    def __init__(self, pattern: str, methods: list[str], handler: Callable):
        self.regex = re.compile("^" + re.sub(r"{(\w+)}", r"(?P<\1>[^/]+)", pattern) + "$")
        self.methods = methods
        self.handler = handler


class HandoverHTTPHandler(BaseHTTPRequestHandler):
    service: HandoverService  # 由工厂函数注入到类属性
    routes: list[_Route] = []

    server_version = "HandoverService/1.0"

    # --- 框架小工具 -----------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:  # 静默常规访问日志
        return

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HandoverError(f"请求体不是合法 JSON: {exc}",
                                code="BAD_JSON", status=400)
        if not isinstance(data, dict):
            raise HandoverError("请求体必须是 JSON 对象", code="BAD_JSON", status=400)
        return data

    def _driver_id(self) -> Optional[str]:
        return self.headers.get("X-Driver-Id")

    def _actor_id(self, header: str, body: dict, field: str,
                  code: str, label: str) -> str:
        actor_id = self.headers.get(header) or body.get(field)
        if not actor_id:
            raise HandoverError(f"缺少{label}身份（{header} 头或 {field} 字段）",
                                code=code, status=401)
        return actor_id

    def _forwarder_id(self, body: dict) -> str:
        return self._actor_id("X-Forwarder-Id", body, "forwarder_id",
                              "FORWARDER_REQUIRED", "货代")

    def _consignee_id(self, body: dict) -> str:
        return self._actor_id("X-Consignee-Id", body, "consignee_id",
                              "CONSIGNEE_REQUIRED", "提货人")

    def _staff_id(self, body: dict) -> str:
        return self._actor_id("X-Staff-Id", body, "staff_id",
                              "STAFF_REQUIRED", "站员")

    def _write_json(self, status: int, body: Any) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _dispatch(self, method: str) -> None:
        path = self.path.split("?", 1)[0]
        allowed: list[str] = []
        for route in self.routes:
            match = route.regex.match(path)
            if match is None:
                continue
            if method not in route.methods:
                # 同一路径可能注册了多个方法不同的路由，继续找
                allowed.extend(route.methods)
                continue
            try:
                body = self._read_json() if method in ("POST", "PUT", "PATCH") else {}
                result = route.handler(self, body, **match.groupdict())
            except HandoverError as exc:
                self._write_json(exc.status, exc.to_dict())
                return
            except Exception as exc:  # noqa: BLE001 - 兜底，防止连接挂死
                self._write_json(500, {"error": {
                    "code": "INTERNAL_ERROR", "message": str(exc)}})
                return
            if result is None:
                result = {"ok": True}
            status, payload = result if isinstance(result, tuple) else (200, result)
            self._write_json(status, payload)
            return
        if allowed:
            self._write_json(405, {"error": {
                "code": "METHOD_NOT_ALLOWED",
                "message": f"{method} 不支持，允许: {', '.join(allowed)}"}})
        else:
            self._write_json(404, {"error": {
                "code": "ROUTE_NOT_FOUND",
                "message": f"路径不存在: {path}"}})

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    # --- 主数据登记 -----------------------------------------------------

    @staticmethod
    def _require(body: dict, field: str) -> Any:
        if field not in body or body[field] in (None, ""):
            raise HandoverError(f"缺少必填字段: {field}",
                                code="MISSING_FIELD", status=400,
                                details={"field": field})
        return body[field]

    def h_create_car(self, body: dict) -> Any:
        return 201, self.service.register_car(
            code=self._require(body, "code"), car_id=body.get("id")).to_dict()

    def h_create_station(self, body: dict) -> Any:
        return 201, self.service.register_station(
            code=self._require(body, "code"), station_id=body.get("id")).to_dict()

    def h_create_driver(self, body: dict) -> Any:
        return 201, self.service.register_driver(
            name=self._require(body, "name"), car_id=body.get("car_id"),
            driver_id=body.get("id")).to_dict()

    def h_assign_driver(self, body: dict, driver_id: str) -> Any:
        return self.service.assign_driver_car(driver_id, body.get("car_id")).to_dict()

    def h_create_waybill(self, body: dict) -> Any:
        return 201, self.service.register_waybill(
            code=self._require(body, "code"),
            origin_station_id=self._require(body, "origin_station_id"),
            destination_station_id=self._require(body, "destination_station_id"),
            waybill_id=body.get("id"),
            forwarder_id=body.get("forwarder_id")).to_dict()

    def h_create_piece(self, body: dict) -> Any:
        return 201, self.service.register_piece(
            waybill_id=self._require(body, "waybill_id"),
            seal_no=self._require(body, "seal_no"),
            car_id=self._require(body, "car_id"),
            piece_id=body.get("id")).to_dict()

    # --- 交接单 ---------------------------------------------------------

    def h_create_doc(self, body: dict) -> Any:
        return 201, self.service.create_handover_doc(
            station_id=self._require(body, "station_id"),
            to_car_id=self._require(body, "to_car_id"),
            piece_ids=self._require(body, "piece_ids"),
            from_car_id=body.get("from_car_id"),
            doc_no=body.get("doc_no")).to_dict()

    def h_pickup_doc(self, body: dict, doc_id: str) -> Any:
        driver_id = self._driver_id() or body.get("driver_id")
        if not driver_id:
            raise HandoverError("缺少司机身份（X-Driver-Id 头或 driver_id 字段）",
                                code="DRIVER_REQUIRED", status=401)
        return self.service.pickup_doc(doc_id, driver_id).to_dict()

    def h_unload(self, body: dict, doc_id: str) -> Any:
        driver_id = self._require_driver(body)
        return self.service.report_unloaded(
            doc_id, driver_id, body.get("piece_ids") or [],
            body.get("report_id", ""))

    def h_load(self, body: dict, doc_id: str) -> Any:
        driver_id = self._require_driver(body)
        return self.service.report_loaded(
            doc_id, driver_id, body.get("piece_ids") or [],
            body.get("report_id", ""))

    def h_cancel_doc(self, body: dict, doc_id: str) -> Any:
        return self.service.cancel_doc(doc_id, body.get("reason")).to_dict()

    def h_get_doc(self, body: dict, doc_id: str) -> Any:
        return self.service.get_doc(doc_id).to_dict()

    # --- 交付 -----------------------------------------------------------

    def h_deliver(self, body: dict) -> Any:
        driver_id = self._require_driver(body)
        return self.service.report_delivered(
            driver_id, body.get("piece_ids") or [],
            body.get("report_id", ""),
            station_id=body.get("station_id"))

    # --- 查询 -----------------------------------------------------------

    def h_waybill_status(self, body: dict, waybill_id: str) -> Any:
        return self.service.waybill_status(waybill_id)

    def h_station_pending(self, body: dict, station_id: str) -> Any:
        return self.service.station_pending(station_id)

    def h_driver_deliverable(self, body: dict, driver_id: str) -> Any:
        return self.service.driver_deliverable(driver_id)

    def h_piece_trace(self, body: dict, piece_id: str) -> Any:
        return self.service.piece_trace(piece_id)

    def h_receipts(self, body: dict) -> Any:
        return {"receipts": self.service.receipts.list_receipts()}

    # --- 货运财务 ---------------------------------------------------------

    def h_create_carrier(self, body: dict) -> Any:
        return 201, self.service.register_carrier(
            code=self._require(body, "code"), name=body.get("name"),
            carrier_id=body.get("id")).to_dict()

    def h_get_carrier(self, body: dict, carrier_id: str) -> Any:
        return self.service.carrier_summary(carrier_id)

    def h_assign_car_carrier(self, body: dict, car_id: str) -> Any:
        return self.service.assign_car_carrier(
            car_id, body.get("carrier_id")).to_dict()

    def h_register_freight(self, body: dict, piece_id: str) -> Any:
        piece = self.service.register_freight(piece_id, body.get("amount"))
        return {"piece_id": piece.id, "agreed_freight": piece.agreed_freight,
                "currency": self.service.finance.currency}

    def h_reduce_freight(self, body: dict, piece_id: str) -> Any:
        result = self.service.reduce_freight(
            piece_id, self._require(body, "dispute_no"), body.get("amount"))
        return (200 if result.get("replayed") else 201), result

    def h_piece_payable(self, body: dict, piece_id: str) -> Any:
        return self.service.piece_payable(piece_id)

    def h_carrier_payables(self, body: dict, carrier_id: str) -> Any:
        return self.service.carrier_payables(carrier_id)

    def h_initiate_settlement(self, body: dict, carrier_id: str) -> Any:
        result = self.service.initiate_settlement(
            carrier_id, self._require(body, "request_no"))
        if result.get("replayed") or not result.get("created"):
            return 200, result
        return 201, result

    def h_list_batches(self, body: dict, carrier_id: str) -> Any:
        return self.service.list_batches(carrier_id)

    def h_get_batch(self, body: dict, batch_id: str) -> Any:
        return self.service.get_batch(batch_id)

    def h_payment_result(self, body: dict, batch_id: str) -> Any:
        return self.service.apply_payment_result(
            batch_id, self._require(body, "result"))

    def h_collect_payment(self, body: dict, batch_id: str) -> Any:
        return self.service.collect_payment_result(batch_id)

    def h_mock_payment_outcome(self, body: dict) -> Any:
        return self.service.mock_payment_set_outcome(
            self._require(body, "batch_no"), self._require(body, "outcome"))

    def h_mock_payment_record(self, body: dict, batch_no: str) -> Any:
        return self.service.mock_payment_record(batch_no)

    def h_mock_payment_records(self, body: dict) -> Any:
        return self.service.mock_payment_records()

    def _require_driver(self, body: dict) -> str:
        driver_id = self._driver_id() or body.get("driver_id")
        if not driver_id:
            raise HandoverError("缺少司机身份（X-Driver-Id 头或 driver_id 字段）",
                                code="DRIVER_REQUIRED", status=401)
        return driver_id

    # --- 调度订舱 ---------------------------------------------------------

    @staticmethod
    def _created_or_replayed(result: dict, created_status: int = 201):
        return (200 if result.get("replayed") else created_status), result

    def h_dispatch_publish_train(self, body: dict) -> Any:
        result = self.service.publish_train(
            op_no=self._require(body, "op_no"),
            business_time=self._require(body, "business_time"),
            train_no=self._require(body, "train_no"),
            car_id=self._require(body, "car_id"),
            origin_station_id=self._require(body, "origin_station_id"),
            dest_station_id=self._require(body, "dest_station_id"),
            planned_departure=self._require(body, "planned_departure"),
            planned_arrival=self._require(body, "planned_arrival"),
            capacity=self._require(body, "capacity"),
            train_id=body.get("id"))
        return self._created_or_replayed(result)

    def h_dispatch_list_trains(self, body: dict) -> Any:
        return self.service.list_trains()

    def h_dispatch_get_train(self, body: dict, train_id: str) -> Any:
        return self.service.get_train_view(train_id)

    def h_dispatch_reschedule_train(self, body: dict, train_id: str) -> Any:
        return self.service.reschedule_train(
            train_id,
            op_no=self._require(body, "op_no"),
            business_time=self._require(body, "business_time"),
            planned_departure=self._require(body, "planned_departure"),
            planned_arrival=self._require(body, "planned_arrival"))

    def h_dispatch_cancel_train(self, body: dict, train_id: str) -> Any:
        return self.service.cancel_train(
            train_id,
            op_no=self._require(body, "op_no"),
            business_time=self._require(body, "business_time"))

    def h_dispatch_depart(self, body: dict, train_id: str) -> Any:
        return self.service.confirm_departure(
            train_id,
            op_no=self._require(body, "op_no"),
            business_time=self._require(body, "business_time"),
            piece_ids=body.get("piece_ids") or [])

    def h_dispatch_arrive(self, body: dict, train_id: str) -> Any:
        return self.service.confirm_arrival(
            train_id,
            op_no=self._require(body, "op_no"),
            business_time=self._require(body, "business_time"),
            actual_arrival=self._require(body, "actual_arrival"))

    def h_dispatch_create_booking(self, body: dict) -> Any:
        result = self.service.create_booking(
            op_no=self._require(body, "op_no"),
            business_time=self._require(body, "business_time"),
            piece_id=self._require(body, "piece_id"),
            latest_arrival=self._require(body, "latest_arrival"),
            booking_id=body.get("id"))
        return self._created_or_replayed(result)

    def h_dispatch_get_booking(self, body: dict, booking_id: str) -> Any:
        return self.service.get_booking_view(booking_id)

    def h_dispatch_retry_booking(self, body: dict, booking_id: str) -> Any:
        return self.service.retry_booking(
            booking_id,
            op_no=self._require(body, "op_no"),
            business_time=self._require(body, "business_time"))

    def h_dispatch_piece_view(self, body: dict, piece_id: str) -> Any:
        return self.service.piece_dispatch_view(piece_id)

    def h_dispatch_status(self, body: dict) -> Any:
        return self.service.dispatch_status()

    # --- 目的站提货 -------------------------------------------------------

    @staticmethod
    def _pickup_status(result: dict, created_status: int = 201):
        return (200 if result.get("replayed") else created_status), result

    def h_create_forwarder(self, body: dict) -> Any:
        return 201, self.service.register_forwarder(
            code=self._require(body, "code"), name=body.get("name"),
            forwarder_id=body.get("id")).to_dict()

    def h_create_consignee(self, body: dict) -> Any:
        return 201, self.service.register_consignee(
            code=self._require(body, "code"), name=body.get("name"),
            consignee_id=body.get("id")).to_dict()

    def h_create_staff(self, body: dict) -> Any:
        return 201, self.service.register_station_staff(
            code=self._require(body, "code"),
            station_id=self._require(body, "station_id"),
            name=body.get("name"), staff_id=body.get("id")).to_dict()

    def h_enable_pickup(self, body: dict, waybill_id: str) -> Any:
        forwarder_id = self._forwarder_id(body)
        result = self.service.enable_pickup(
            forwarder_id=forwarder_id, waybill_id=waybill_id,
            assignments=self._require(body, "assignments"),
            op_no=self._require(body, "op_no"))
        return self._pickup_status(result)

    def h_delegate(self, body: dict) -> Any:
        consignee_id = self._consignee_id(body)
        result = self.service.delegate_pickup(
            consignee_id=consignee_id,
            piece_ids=self._require(body, "piece_ids"),
            to_consignee_id=self._require(body, "to_consignee_id"),
            deadline=self._require(body, "deadline"),
            op_no=self._require(body, "op_no"))
        return self._pickup_status(result)

    def h_revoke_grant(self, body: dict, auth_id: str) -> Any:
        consignee_id = self._consignee_id(body)
        result = self.service.revoke_grant(
            consignee_id=consignee_id, auth_id=auth_id,
            op_no=self._require(body, "op_no"))
        return self._pickup_status(result, created_status=200)

    def h_create_prep_order(self, body: dict) -> Any:
        staff_id = self._staff_id(body)
        result = self.service.create_prep_order(
            staff_id=staff_id,
            consignee_id=self._require(body, "consignee_id"),
            piece_ids=self._require(body, "piece_ids"),
            op_no=self._require(body, "op_no"))
        return self._pickup_status(result)

    def h_confirm_pickup(self, body: dict, order_id: str) -> Any:
        consignee_id = self._consignee_id(body)
        result = self.service.confirm_pickup(
            consignee_id=consignee_id, order_id=order_id,
            piece_ids=self._require(body, "piece_ids"),
            op_no=self._require(body, "op_no"))
        return self._pickup_status(result)

    def h_handover_pickup(self, body: dict, order_id: str) -> Any:
        staff_id = self._staff_id(body)
        result = self.service.handover_pickup(
            staff_id=staff_id, order_id=order_id,
            confirmation_id=self._require(body, "confirmation_id"),
            op_no=self._require(body, "op_no"))
        return self._pickup_status(result, created_status=200)

    def h_return_pieces(self, body: dict, order_id: str) -> Any:
        staff_id = self._staff_id(body)
        result = self.service.return_prep_pieces(
            staff_id=staff_id, order_id=order_id,
            piece_ids=self._require(body, "piece_ids"),
            op_no=self._require(body, "op_no"), reason=body.get("reason"))
        return self._pickup_status(result, created_status=200)

    def h_station_inventory(self, body: dict, station_id: str) -> Any:
        # 站员身份核对：站员须归属该站点（GET 无请求体，身份只走请求头）
        staff_id = self._staff_id({})
        staff = self.service.pickup.require_staff(staff_id)
        if staff.station_id != station_id:
            raise HandoverError(
                f"站员不属于站点 {station_id}",
                code="STAFF_STATION_MISMATCH", status=409,
                details={"staff_id": staff_id, "station_id": station_id})
        return self.service.station_pickup_inventory(station_id)

    def h_station_vouchers(self, body: dict, station_id: str) -> Any:
        staff_id = self._staff_id({})
        staff = self.service.pickup.require_staff(staff_id)
        if staff.station_id != station_id:
            raise HandoverError(
                f"站员不属于站点 {station_id}",
                code="STAFF_STATION_MISMATCH", status=409,
                details={"staff_id": staff_id, "station_id": station_id})
        return self.service.station_pickup_vouchers(station_id)

    def h_consignee_pieces(self, body: dict, consignee_id: str) -> Any:
        # 收货方只能查本人：路径身份须与请求头一致
        requester = self._consignee_id({})
        if requester != consignee_id:
            raise HandoverError(
                "收货方只能查询本人当前有权领取的件",
                code="CONSIGNEE_FORBIDDEN", status=403,
                details={"requester_id": requester,
                         "requested_id": consignee_id})
        return self.service.consignee_pickup_pieces(consignee_id)

    def h_consignee_orders(self, body: dict, consignee_id: str) -> Any:
        requester = self._consignee_id({})
        if requester != consignee_id:
            raise HandoverError(
                "收货方只能查询本人的备货单",
                code="CONSIGNEE_FORBIDDEN", status=403,
                details={"requester_id": requester,
                         "requested_id": consignee_id})
        return self.service.consignee_prep_orders(consignee_id)

    def h_consignee_vouchers(self, body: dict, consignee_id: str) -> Any:
        requester = self._consignee_id({})
        if requester != consignee_id:
            raise HandoverError(
                "收货方只能查询本人的签收凭证",
                code="CONSIGNEE_FORBIDDEN", status=403,
                details={"requester_id": requester,
                         "requested_id": consignee_id})
        return self.service.consignee_vouchers(consignee_id)

    def h_get_prep_order(self, body: dict, order_id: str) -> Any:
        return self.service.get_prep_order(order_id)

    def h_get_voucher(self, body: dict, voucher_no: str) -> Any:
        return self.service.get_pickup_voucher(voucher_no)

    def h_piece_pickup_view(self, body: dict, piece_id: str) -> Any:
        return self.service.piece_pickup_view(piece_id)

    def h_pickup_server_time(self, body: dict) -> Any:
        return self.service.pickup_server_time()


def _build_routes(handler: type[HandoverHTTPHandler]) -> None:
    r = handler.routes
    r.append(_Route("/api/v1/cars", ["POST"], handler.h_create_car))
    r.append(_Route("/api/v1/stations", ["POST"], handler.h_create_station))
    r.append(_Route("/api/v1/drivers", ["POST"], handler.h_create_driver))
    r.append(_Route("/api/v1/drivers/{driver_id}/car", ["POST"], handler.h_assign_driver))
    r.append(_Route("/api/v1/waybills", ["POST"], handler.h_create_waybill))
    r.append(_Route("/api/v1/pieces", ["POST"], handler.h_create_piece))

    r.append(_Route("/api/v1/handover-docs", ["POST"], handler.h_create_doc))
    r.append(_Route("/api/v1/handover-docs/{doc_id}", ["GET"], handler.h_get_doc))
    r.append(_Route("/api/v1/handover-docs/{doc_id}/pickup", ["POST"], handler.h_pickup_doc))
    r.append(_Route("/api/v1/handover-docs/{doc_id}/unload", ["POST"], handler.h_unload))
    r.append(_Route("/api/v1/handover-docs/{doc_id}/load", ["POST"], handler.h_load))
    r.append(_Route("/api/v1/handover-docs/{doc_id}/cancel", ["POST"], handler.h_cancel_doc))

    r.append(_Route("/api/v1/deliveries", ["POST"], handler.h_deliver))

    r.append(_Route("/api/v1/waybills/{waybill_id}/status", ["GET"],
                    handler.h_waybill_status))
    r.append(_Route("/api/v1/stations/{station_id}/pending", ["GET"],
                    handler.h_station_pending))
    r.append(_Route("/api/v1/drivers/{driver_id}/deliverable", ["GET"],
                    handler.h_driver_deliverable))
    r.append(_Route("/api/v1/pieces/{piece_id}/trace", ["GET"], handler.h_piece_trace))
    r.append(_Route("/api/v1/receipts", ["GET"], handler.h_receipts))

    # 货运财务
    r.append(_Route("/api/v1/carriers", ["POST"], handler.h_create_carrier))
    r.append(_Route("/api/v1/carriers/{carrier_id}", ["GET"], handler.h_get_carrier))
    r.append(_Route("/api/v1/cars/{car_id}/carrier", ["POST"],
                    handler.h_assign_car_carrier))
    r.append(_Route("/api/v1/pieces/{piece_id}/freight", ["POST"],
                    handler.h_register_freight))
    r.append(_Route("/api/v1/pieces/{piece_id}/reductions", ["POST"],
                    handler.h_reduce_freight))
    r.append(_Route("/api/v1/pieces/{piece_id}/payable", ["GET"],
                    handler.h_piece_payable))
    r.append(_Route("/api/v1/carriers/{carrier_id}/payables", ["GET"],
                    handler.h_carrier_payables))
    r.append(_Route("/api/v1/carriers/{carrier_id}/settlements", ["POST"],
                    handler.h_initiate_settlement))
    r.append(_Route("/api/v1/carriers/{carrier_id}/settlement-batches", ["GET"],
                    handler.h_list_batches))
    r.append(_Route("/api/v1/settlement-batches/{batch_id}", ["GET"],
                    handler.h_get_batch))
    r.append(_Route("/api/v1/settlement-batches/{batch_id}/payment-result",
                    ["POST"], handler.h_payment_result))
    r.append(_Route("/api/v1/settlement-batches/{batch_id}/collect",
                    ["POST"], handler.h_collect_payment))
    r.append(_Route("/api/v1/mock-payments", ["POST"],
                    handler.h_mock_payment_outcome))
    r.append(_Route("/api/v1/mock-payments", ["GET"],
                    handler.h_mock_payment_records))
    r.append(_Route("/api/v1/mock-payments/{batch_no}", ["GET"],
                    handler.h_mock_payment_record))

    # 调度订舱
    r.append(_Route("/api/v1/dispatch/status", ["GET"],
                    handler.h_dispatch_status))
    r.append(_Route("/api/v1/dispatch/trains", ["POST"],
                    handler.h_dispatch_publish_train))
    r.append(_Route("/api/v1/dispatch/trains", ["GET"],
                    handler.h_dispatch_list_trains))
    r.append(_Route("/api/v1/dispatch/trains/{train_id}", ["GET"],
                    handler.h_dispatch_get_train))
    r.append(_Route("/api/v1/dispatch/trains/{train_id}/reschedule", ["POST"],
                    handler.h_dispatch_reschedule_train))
    r.append(_Route("/api/v1/dispatch/trains/{train_id}/cancel", ["POST"],
                    handler.h_dispatch_cancel_train))
    r.append(_Route("/api/v1/dispatch/trains/{train_id}/depart", ["POST"],
                    handler.h_dispatch_depart))
    r.append(_Route("/api/v1/dispatch/trains/{train_id}/arrive", ["POST"],
                    handler.h_dispatch_arrive))
    r.append(_Route("/api/v1/dispatch/bookings", ["POST"],
                    handler.h_dispatch_create_booking))
    r.append(_Route("/api/v1/dispatch/bookings/{booking_id}", ["GET"],
                    handler.h_dispatch_get_booking))
    r.append(_Route("/api/v1/dispatch/bookings/{booking_id}/retry", ["POST"],
                    handler.h_dispatch_retry_booking))
    r.append(_Route("/api/v1/dispatch/pieces/{piece_id}", ["GET"],
                    handler.h_dispatch_piece_view))

    # 目的站提货
    r.append(_Route("/api/v1/forwarders", ["POST"], handler.h_create_forwarder))
    r.append(_Route("/api/v1/consignees", ["POST"], handler.h_create_consignee))
    r.append(_Route("/api/v1/station-staff", ["POST"], handler.h_create_staff))
    r.append(_Route("/api/v1/pickup/server-time", ["GET"],
                    handler.h_pickup_server_time))
    r.append(_Route("/api/v1/waybills/{waybill_id}/pickup-enable", ["POST"],
                    handler.h_enable_pickup))
    r.append(_Route("/api/v1/pickup-grants", ["POST"], handler.h_delegate))
    r.append(_Route("/api/v1/pickup-grants/{auth_id}/revoke", ["POST"],
                    handler.h_revoke_grant))
    r.append(_Route("/api/v1/prep-orders", ["POST"],
                    handler.h_create_prep_order))
    r.append(_Route("/api/v1/prep-orders/{order_id}", ["GET"],
                    handler.h_get_prep_order))
    r.append(_Route("/api/v1/prep-orders/{order_id}/confirm", ["POST"],
                    handler.h_confirm_pickup))
    r.append(_Route("/api/v1/prep-orders/{order_id}/handover", ["POST"],
                    handler.h_handover_pickup))
    r.append(_Route("/api/v1/prep-orders/{order_id}/return", ["POST"],
                    handler.h_return_pieces))
    r.append(_Route("/api/v1/stations/{station_id}/pickup-inventory", ["GET"],
                    handler.h_station_inventory))
    r.append(_Route("/api/v1/stations/{station_id}/pickup-vouchers", ["GET"],
                    handler.h_station_vouchers))
    r.append(_Route("/api/v1/consignees/{consignee_id}/pickup-pieces", ["GET"],
                    handler.h_consignee_pieces))
    r.append(_Route("/api/v1/consignees/{consignee_id}/prep-orders", ["GET"],
                    handler.h_consignee_orders))
    r.append(_Route("/api/v1/consignees/{consignee_id}/vouchers", ["GET"],
                    handler.h_consignee_vouchers))
    r.append(_Route("/api/v1/pickup-vouchers/{voucher_no}", ["GET"],
                    handler.h_get_voucher))
    r.append(_Route("/api/v1/pieces/{piece_id}/pickup", ["GET"],
                    handler.h_piece_pickup_view))


def create_server(host: str = "127.0.0.1", port: int = 0,
                  service: Optional[HandoverService] = None,
                  data_file: Optional[str] = None
                  ) -> ThreadingHTTPServer:
    """构造可直接 ``serve_forever()`` 的服务器；port=0 时由系统分配端口。

    ``data_file`` 非空时启用 JSON 快照持久化（进程重启后自动恢复）。
    """
    if service is None:
        store = JsonFileStore(data_file) if data_file else None
        service = HandoverService(store=store)

    handler = type("BoundHandoverHTTPHandler", (HandoverHTTPHandler,),
                   {"service": service, "routes": []})
    _build_routes(handler)

    server = ThreadingHTTPServer((host, port), handler)
    server.service = service  # type: ignore[attr-defined]
    return server
