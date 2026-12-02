"""调度订舱 HTTP 端到端测试：真实启动 ThreadingHTTPServer，走 JSON over HTTP。"""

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


class DispatchHTTPTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.server = create_server("127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.http = HttpClient(f"http://127.0.0.1:{self.port}")
        self._op = 0
        self._seed()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _seed(self) -> None:
        _, self.st_a = self.http.request("POST", "/api/v1/stations",
                                         {"code": "STA"})
        _, self.st_b = self.http.request("POST", "/api/v1/stations",
                                         {"code": "STB"})
        _, self.car1 = self.http.request("POST", "/api/v1/cars",
                                         {"code": "C001"})
        _, self.car2 = self.http.request("POST", "/api/v1/cars",
                                         {"code": "C002"})
        _, self.drv1 = self.http.request(
            "POST", "/api/v1/drivers",
            {"name": "赵司机", "car_id": self.car1["id"]})
        _, self.drv2 = self.http.request(
            "POST", "/api/v1/drivers",
            {"name": "钱司机", "car_id": self.car2["id"]})
        _, self.wb = self.http.request("POST", "/api/v1/waybills", {
            "code": "WB-1", "origin_station_id": self.st_a["id"],
            "destination_station_id": self.st_b["id"]})

    def _op_no(self) -> str:
        self._op += 1
        return f"OP-{self._op}"

    def _stage_piece(self, seal: str):
        """登记货件并卸到 A 站待装（走既有交接流程后取消单据）。"""
        _, piece = self.http.request("POST", "/api/v1/pieces", {
            "waybill_id": self.wb["id"], "seal_no": seal,
            "car_id": self.car1["id"]})
        _, doc = self.http.request("POST", "/api/v1/handover-docs", {
            "station_id": self.st_a["id"], "from_car_id": self.car1["id"],
            "to_car_id": self.car2["id"], "piece_ids": [piece["id"]]})
        self.http.request(
            "POST", f"/api/v1/handover-docs/{doc['id']}/unload",
            {"piece_ids": [piece["id"]], "report_id": f"RPT-U-{seal}"},
            driver_id=self.drv1["id"])
        self.http.request("POST", f"/api/v1/handover-docs/{doc['id']}/cancel",
                          {"reason": "卸下待装"})
        return piece

    def _publish(self, train_no, car, origin, dest, dep, arr, capacity=2,
                 business_time=0):
        return self.http.request("POST", "/api/v1/dispatch/trains", {
            "op_no": self._op_no(), "business_time": business_time,
            "train_no": train_no, "car_id": car["id"],
            "origin_station_id": origin["id"],
            "dest_station_id": dest["id"], "planned_departure": dep,
            "planned_arrival": arr, "capacity": capacity})

    def _book(self, piece, latest, business_time=0, op_no=None):
        return self.http.request("POST", "/api/v1/dispatch/bookings", {
            "op_no": op_no or self._op_no(), "business_time": business_time,
            "piece_id": piece["id"], "latest_arrival": latest})


class TestDispatchHTTPFlow(DispatchHTTPTestBase):
    def test_full_dispatch_flow_over_http(self):
        piece = self._stage_piece("SEAL-1")
        # 发布车次
        status, published = self._publish("G1", self.car1, self.st_a,
                                          self.st_b, 10, 50, capacity=2)
        self.assertEqual(status, 201)
        train = published["train"]
        self.assertEqual(train["remaining"], 2)
        self.assertIsNone(train["manifest"])

        # 订舱：占住全程位置
        status, booked = self._book(piece, latest=100)
        self.assertEqual(status, 201)
        booking = booked["booking"]
        self.assertEqual(booking["status"], "SCHEDULED")
        self.assertEqual(booking["legs"][0]["train_no"], "G1")

        # 车次余量查询
        status, view = self.http.request(
            "GET", f"/api/v1/dispatch/trains/{train['id']}")
        self.assertEqual(view["train"]["remaining"], 1)
        self.assertEqual(view["train"]["legs"][0]["piece_id"], piece["id"])

        # 确认发车（实际装走清单）
        status, departed = self.http.request(
            "POST", f"/api/v1/dispatch/trains/{train['id']}/depart",
            {"op_no": self._op_no(), "business_time": 10,
             "piece_ids": [piece["id"]]})
        self.assertEqual(status, 200)
        self.assertEqual(departed["train"]["manifest"], [piece["id"]])

        # 在途不能提前交付
        status, err = self.http.request(
            "POST", "/api/v1/deliveries",
            {"piece_ids": [piece["id"]], "report_id": "RPT-EARLY"},
            driver_id=self.drv1["id"])
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "PIECE_IN_TRANSIT")

        # 确认到站
        status, arrived = self.http.request(
            "POST", f"/api/v1/dispatch/trains/{train['id']}/arrive",
            {"op_no": self._op_no(), "business_time": 50,
             "actual_arrival": 50})
        self.assertEqual(status, 200)
        self.assertEqual(arrived["arrived"][0]["disposition"],
                         "ON_CAR_AT_DESTINATION")

        # 货件调度视图：实际位置 / 已走车次 / 等待原因
        status, view = self.http.request(
            "GET", f"/api/v1/dispatch/pieces/{piece['id']}")
        self.assertEqual(view["actual_position"]["kind"],
                         "ON_CAR_AT_STATION")
        self.assertEqual([r["train_no"] for r in view["rides"]], ["G1"])
        self.assertEqual(view["waiting"]["reason"], "AWAITING_DELIVERY")

        # 原交付操作确认
        status, delivered = self.http.request(
            "POST", "/api/v1/deliveries",
            {"piece_ids": [piece["id"]], "report_id": "RPT-D1"},
            driver_id=self.drv1["id"])
        self.assertEqual(status, 200)
        self.assertEqual(delivered["results"][0]["status"], "DELIVERED")

    def test_unscheduled_then_retry_over_http(self):
        piece = self._stage_piece("SEAL-1")
        # 无可行车次：订舱保持待安排
        status, booked = self._book(piece, latest=100)
        self.assertEqual(status, 201)
        booking = booked["booking"]
        self.assertEqual(booking["status"], "UNSCHEDULED")
        # 补开车次后重试
        self._publish("G1", self.car1, self.st_a, self.st_b, 10, 50)
        status, retried = self.http.request(
            "POST", f"/api/v1/dispatch/bookings/{booking['id']}/retry",
            {"op_no": self._op_no(), "business_time": 0})
        self.assertEqual(status, 200)
        self.assertEqual(retried["booking"]["status"], "SCHEDULED")
        self.assertEqual(retried["booking"]["latest_arrival"], 100)

    def test_op_idempotency_over_http(self):
        body = {"op_no": "OP-X", "business_time": 0, "train_no": "G1",
                "car_id": self.car1["id"],
                "origin_station_id": self.st_a["id"],
                "dest_station_id": self.st_b["id"],
                "planned_departure": 10, "planned_arrival": 50,
                "capacity": 2}
        s1, r1 = self.http.request("POST", "/api/v1/dispatch/trains", body)
        s2, r2 = self.http.request("POST", "/api/v1/dispatch/trains", body)
        self.assertEqual((s1, s2), (201, 200))
        self.assertTrue(r2["replayed"])
        self.assertEqual(r1["train"]["id"], r2["train"]["id"])
        # 同号不同内容 → 409
        conflict = dict(body, train_no="G2")
        status, err = self.http.request("POST", "/api/v1/dispatch/trains",
                                        conflict)
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "DISPATCH_OP_CONFLICT")

    def test_error_mapping_over_http(self):
        # 缺 op_no → 400
        status, err = self.http.request("POST", "/api/v1/dispatch/trains", {
            "business_time": 0, "train_no": "G1", "car_id": self.car1["id"],
            "origin_station_id": self.st_a["id"],
            "dest_station_id": self.st_b["id"], "planned_departure": 10,
            "planned_arrival": 50, "capacity": 2})
        self.assertEqual(status, 400)
        # 未知车次 → 404
        status, err = self.http.request(
            "GET", "/api/v1/dispatch/trains/trn_none")
        self.assertEqual(status, 404)
        self.assertEqual(err["error"]["code"], "TRAIN_NOT_FOUND")
        # 营业时刻倒退 → 422
        self._publish("G1", self.car1, self.st_a, self.st_b, 100, 200,
                      business_time=100)
        status, err = self._publish("G2", self.car2, self.st_a, self.st_b,
                                    100, 200, business_time=50)
        self.assertEqual(status, 422)
        self.assertEqual(err["error"]["code"], "BUSINESS_TIME_REGRESS")
        # 未到公布出发时刻确认发车 → 422
        _, published = self._publish("G3", self.car2, self.st_a, self.st_b,
                                     200, 300, business_time=100)
        status, err = self.http.request(
            "POST",
            f"/api/v1/dispatch/trains/{published['train']['id']}/depart",
            {"op_no": self._op_no(), "business_time": 150, "piece_ids": []})
        self.assertEqual(status, 422)
        self.assertEqual(err["error"]["code"], "TRAIN_NOT_DUE")

    def test_booked_piece_blocked_from_handover_doc_over_http(self):
        piece = self._stage_piece("SEAL-1")
        self._publish("G1", self.car1, self.st_a, self.st_b, 10, 50)
        self._book(piece, latest=100)
        status, err = self.http.request("POST", "/api/v1/handover-docs", {
            "station_id": self.st_a["id"], "to_car_id": self.car2["id"],
            "piece_ids": [piece["id"]]})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "PIECE_IN_BOOKING")

    def test_dispatch_status_and_train_list_over_http(self):
        self._publish("G1", self.car1, self.st_a, self.st_b, 10, 50)
        status, listing = self.http.request("GET", "/api/v1/dispatch/trains")
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["trains"]), 1)
        self.assertEqual(listing["trains"][0]["remaining"], 2)
        status, summary = self.http.request("GET", "/api/v1/dispatch/status")
        self.assertEqual(summary["business_time"], 0)
        self.assertEqual(summary["train_count"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
