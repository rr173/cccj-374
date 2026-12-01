"""HTTP 端到端测试：真实启动 ThreadingHTTPServer，走 JSON over HTTP。"""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request

from handover.httpapi import create_server


class HttpClient:
    def __init__(self, base_url: str) -> None:
        self.base = base_url

    def request(self, method: str, path: str, body: dict | None = None,
                driver_id: str | None = None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if driver_id:
            headers["X-Driver-Id"] = driver_id
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class HTTPTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.server = create_server("127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.http = HttpClient(f"http://127.0.0.1:{self.port}")
        self._seed()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _seed(self) -> None:
        _, self.st_a = self.http.request("POST", "/api/v1/stations", {"code": "STA"})
        _, self.st_b = self.http.request("POST", "/api/v1/stations", {"code": "STB"})
        _, self.car1 = self.http.request("POST", "/api/v1/cars", {"code": "C001"})
        _, self.car2 = self.http.request("POST", "/api/v1/cars", {"code": "C002"})
        _, self.drv1 = self.http.request(
            "POST", "/api/v1/drivers",
            {"name": "赵司机", "car_id": self.car1["id"]})
        _, self.drv2 = self.http.request(
            "POST", "/api/v1/drivers",
            {"name": "钱司机", "car_id": self.car2["id"]})
        _, self.wb = self.http.request("POST", "/api/v1/waybills", {
            "code": "WB-1",
            "origin_station_id": self.st_a["id"],
            "destination_station_id": self.st_b["id"]})
        self.pieces = []
        for seal in ("SEAL-1", "SEAL-2"):
            _, piece = self.http.request("POST", "/api/v1/pieces", {
                "waybill_id": self.wb["id"],
                "seal_no": seal, "car_id": self.car1["id"]})
            self.pieces.append(piece)


class TestHTTPEndToEnd(HTTPTestBase):
    def test_full_flow_over_http(self):
        p1, p2 = self.pieces
        # 创建交接单（旧车 → 新车）
        status, doc = self.http.request("POST", "/api/v1/handover-docs", {
            "station_id": self.st_a["id"],
            "from_car_id": self.car1["id"],
            "to_car_id": self.car2["id"],
            "piece_ids": [p1["id"], p2["id"]]})
        self.assertEqual(status, 201)

        # 司机领取
        status, picked = self.http.request(
            "POST", f"/api/v1/handover-docs/{doc['id']}/pickup",
            {}, driver_id=self.drv1["id"])
        self.assertEqual(status, 200)
        self.assertEqual(picked["issued_to_driver_id"], self.drv1["id"])

        # 旧车卸车
        status, unload = self.http.request(
            "POST", f"/api/v1/handover-docs/{doc['id']}/unload",
            {"piece_ids": [p1["id"], p2["id"]], "report_id": "RPT-U1"},
            driver_id=self.drv1["id"])
        self.assertEqual(status, 200)
        self.assertTrue(all(r["receipt"]["accepted"] for r in unload["results"]))

        # 站内待装查询
        status, pending = self.http.request(
            "GET", f"/api/v1/stations/{self.st_a['id']}/pending")
        self.assertEqual(pending["count"], 2)

        # 新车装车
        status, load = self.http.request(
            "POST", f"/api/v1/handover-docs/{doc['id']}/load",
            {"piece_ids": [p1["id"], p2["id"]], "report_id": "RPT-L1"},
            driver_id=self.drv2["id"])
        self.assertEqual(status, 200)
        self.assertEqual({r["status"] for r in load["results"]}, {"LOADED"})

        # 单据自动完结
        status, doc_view = self.http.request(
            "GET", f"/api/v1/handover-docs/{doc['id']}")
        self.assertEqual(doc_view["status"], "COMPLETED")

        # 新车司机交付
        status, delivery = self.http.request(
            "POST", "/api/v1/deliveries",
            {"piece_ids": [p1["id"], p2["id"]], "report_id": "RPT-D1"},
            driver_id=self.drv2["id"])
        self.assertEqual(status, 200)

        # 运单查询：已齐
        status, wb_status = self.http.request(
            "GET", f"/api/v1/waybills/{self.wb['id']}/status")
        self.assertTrue(wb_status["complete"])
        self.assertEqual(wb_status["outstanding_piece_ids"], [])

        # 模拟回执留档
        status, receipts = self.http.request("GET", "/api/v1/receipts")
        self.assertEqual([r["kind"] for r in receipts["receipts"]],
                         ["UNLOAD", "UNLOAD", "LOAD", "LOAD", "DELIVER", "DELIVER"])

    def test_offline_retry_replays_first_fact(self):
        p1 = self.pieces[0]
        _, doc = self.http.request("POST", "/api/v1/handover-docs", {
            "station_id": self.st_a["id"],
            "from_car_id": self.car1["id"],
            "to_car_id": self.car2["id"], "piece_ids": [p1["id"]]})
        payload = {"piece_ids": [p1["id"]], "report_id": "RPT-RETRY-1"}
        s1, r1 = self.http.request(
            "POST", f"/api/v1/handover-docs/{doc['id']}/unload",
            payload, driver_id=self.drv1["id"])
        s2, r2 = self.http.request(
            "POST", f"/api/v1/handover-docs/{doc['id']}/unload",
            payload, driver_id=self.drv1["id"])
        self.assertEqual((s1, s2), (200, 200))
        self.assertNotIn("replayed", r1)
        self.assertTrue(r2["replayed"])
        self.assertEqual(r1["results"], r2["results"])

    def test_chain_conflict_returns_409(self):
        p1 = self.pieces[0]
        _, doc = self.http.request("POST", "/api/v1/handover-docs", {
            "station_id": self.st_a["id"],
            "from_car_id": self.car1["id"],
            "to_car_id": self.car2["id"], "piece_ids": [p1["id"]]})
        # 卸车后货件在站端，旧车司机再报交付 → 409 责任链冲突
        self.http.request(
            "POST", f"/api/v1/handover-docs/{doc['id']}/unload",
            {"piece_ids": [p1["id"]], "report_id": "RPT-U1"},
            driver_id=self.drv1["id"])
        status, err = self.http.request(
            "POST", "/api/v1/deliveries",
            {"piece_ids": [p1["id"]], "report_id": "RPT-D-BAD"},
            driver_id=self.drv1["id"])
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "PIECE_NOT_ON_DRIVER_CAR")
        self.assertIn("details", err["error"])

    def test_delivered_is_terminal(self):
        p1 = self.pieces[0]
        # 原车直接交付
        status, _ = self.http.request(
            "POST", "/api/v1/deliveries",
            {"piece_ids": [p1["id"]], "report_id": "RPT-D1"},
            driver_id=self.drv1["id"])
        self.assertEqual(status, 200)
        # 再建换挂单 → 409，交付不可冲销
        status, err = self.http.request("POST", "/api/v1/handover-docs", {
            "station_id": self.st_a["id"],
            "from_car_id": self.car1["id"],
            "to_car_id": self.car2["id"], "piece_ids": [p1["id"]]})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "PIECE_ALREADY_DELIVERED")

    def test_partial_cancel_semantics_over_http(self):
        p1, p2 = self.pieces
        _, doc = self.http.request("POST", "/api/v1/handover-docs", {
            "station_id": self.st_a["id"],
            "from_car_id": self.car1["id"],
            "to_car_id": self.car2["id"],
            "piece_ids": [p1["id"], p2["id"]]})
        # 两件都卸下，只装 p1
        self.http.request(
            "POST", f"/api/v1/handover-docs/{doc['id']}/unload",
            {"piece_ids": [p1["id"], p2["id"]], "report_id": "RPT-U1"},
            driver_id=self.drv1["id"])
        self.http.request(
            "POST", f"/api/v1/handover-docs/{doc['id']}/load",
            {"piece_ids": [p1["id"]], "report_id": "RPT-L1"},
            driver_id=self.drv2["id"])
        status, cancelled = self.http.request(
            "POST", f"/api/v1/handover-docs/{doc['id']}/cancel",
            {"reason": "部分换装"})
        self.assertEqual(status, 200)
        self.assertEqual(cancelled["status"], "CANCELLED")

        # p2 留站端待装
        _, pending = self.http.request(
            "GET", f"/api/v1/stations/{self.st_a['id']}/pending")
        self.assertEqual([p["id"] for p in pending["pieces"]], [p2["id"]])
        # 司机可交付清单：新车有 p1，旧车已空
        _, new_driver = self.http.request(
            "GET", f"/api/v1/drivers/{self.drv2['id']}/deliverable")
        self.assertEqual([p["id"] for p in new_driver["pieces"]], [p1["id"]])
        _, old_driver = self.http.request(
            "GET", f"/api/v1/drivers/{self.drv1['id']}/deliverable")
        self.assertEqual(old_driver["pieces"], [])

    def test_validation_and_not_found_mapping(self):
        # 缺 report_id → 400
        p1 = self.pieces[0]
        _, doc = self.http.request("POST", "/api/v1/handover-docs", {
            "station_id": self.st_a["id"],
            "from_car_id": self.car1["id"],
            "to_car_id": self.car2["id"], "piece_ids": [p1["id"]]})
        status, err = self.http.request(
            "POST", f"/api/v1/handover-docs/{doc['id']}/unload",
            {"piece_ids": [p1["id"]]}, driver_id=self.drv1["id"])
        self.assertEqual(status, 400)
        # 未知资源 → 404
        status, err = self.http.request(
            "GET", "/api/v1/waybills/wb_nonexistent/status")
        self.assertEqual(status, 404)
        # 缺司机身份 → 401
        status, err = self.http.request(
            "POST", f"/api/v1/handover-docs/{doc['id']}/unload",
            {"piece_ids": [p1["id"]], "report_id": "RPT-X"})
        self.assertEqual(status, 401)

    def test_piece_trace_endpoint(self):
        p1 = self.pieces[0]
        status, trace = self.http.request(
            "GET", f"/api/v1/pieces/{p1['id']}/trace")
        self.assertEqual(status, 200)
        self.assertEqual(trace["events"][0]["event_type"], "PIECE_REGISTERED")
        self.assertEqual(trace["piece"]["seal_no"], "SEAL-1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
