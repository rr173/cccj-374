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

    def _write_json(self, status: int, body: Any) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _dispatch(self, method: str) -> None:
        path = self.path.split("?", 1)[0]
        for route in self.routes:
            match = route.regex.match(path)
            if match is None:
                continue
            if method not in route.methods:
                self._write_json(405, {"error": {
                    "code": "METHOD_NOT_ALLOWED",
                    "message": f"{method} 不支持，允许: {', '.join(route.methods)}"}})
                return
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
            waybill_id=body.get("id")).to_dict()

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

    def _require_driver(self, body: dict) -> str:
        driver_id = self._driver_id() or body.get("driver_id")
        if not driver_id:
            raise HandoverError("缺少司机身份（X-Driver-Id 头或 driver_id 字段）",
                                code="DRIVER_REQUIRED", status=401)
        return driver_id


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


def create_server(host: str = "127.0.0.1", port: int = 0,
                  service: Optional[HandoverService] = None
                  ) -> ThreadingHTTPServer:
    """构造可直接 ``serve_forever()`` 的服务器；port=0 时由系统分配端口。"""
    service = service or HandoverService()

    handler = type("BoundHandoverHTTPHandler", (HandoverHTTPHandler,),
                   {"service": service, "routes": []})
    _build_routes(handler)

    server = ThreadingHTTPServer((host, port), handler)
    server.service = service  # type: ignore[attr-defined]
    return server
