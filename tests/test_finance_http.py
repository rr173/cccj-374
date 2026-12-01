"""货运财务 HTTP 端到端测试：真实 socket 走 JSON over HTTP。"""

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


class FinanceHTTPTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.server = create_server("127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.http = HttpClient(f"http://127.0.0.1:{self.port}")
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
        _, self.drv1 = self.http.request(
            "POST", "/api/v1/drivers",
            {"name": "赵司机", "car_id": self.car1["id"]})
        _, self.wb = self.http.request("POST", "/api/v1/waybills", {
            "code": "WB-1", "origin_station_id": self.st_a["id"],
            "destination_station_id": self.st_b["id"]})
        _, self.carrier = self.http.request(
            "POST", "/api/v1/carriers", {"code": "CARR-1", "name": "顺达承运"})
        self.http.request("POST", f"/api/v1/cars/{self.car1['id']}/carrier",
                          {"carrier_id": self.carrier["id"]})

    def _piece(self, seal: str, freight: int | None = None):
        _, p = self.http.request("POST", "/api/v1/pieces", {
            "waybill_id": self.wb["id"], "seal_no": seal,
            "car_id": self.car1["id"]})
        if freight is not None:
            status, _ = self.http.request(
                "POST", f"/api/v1/pieces/{p['id']}/freight",
                {"amount": freight})
            self.assertEqual(status, 200)
        return p

    def _deliver(self, piece_ids, report_id: str):
        return self.http.request(
            "POST", "/api/v1/deliveries",
            {"piece_ids": piece_ids, "report_id": report_id},
            driver_id=self.drv1["id"])


class TestFinanceHTTP(FinanceHTTPTestBase):
    def test_full_finance_flow_over_http(self):
        p1 = self._piece("SEAL-1", freight=10000)
        p2 = self._piece("SEAL-2", freight=4000)
        # 交付产生应付
        status, resp = self._deliver([p1["id"], p2["id"]], "RPT-D1")
        self.assertEqual(status, 200)
        self.assertEqual(resp["results"][0]["payable"]["agreed_amount"], 10000)

        # 单件应付视图
        status, view = self.http.request(
            "GET", f"/api/v1/pieces/{p1['id']}/payable")
        self.assertEqual(status, 200)
        self.assertEqual(view["unpaid"], 10000)
        self.assertEqual(view["currency"], "CNY")

        # 争议调减（幂等）
        status, red = self.http.request(
            "POST", f"/api/v1/pieces/{p1['id']}/reductions",
            {"dispute_no": "DSP-1", "amount": 2000})
        self.assertEqual(status, 201)
        self.assertEqual(red["payable"]["adjusted_amount"], 8000)
        status, red2 = self.http.request(
            "POST", f"/api/v1/pieces/{p1['id']}/reductions",
            {"dispute_no": "DSP-1", "amount": 2000})
        self.assertEqual(status, 200)
        self.assertTrue(red2["replayed"])

        # 发起结算
        status, settle = self.http.request(
            "POST", f"/api/v1/carriers/{self.carrier['id']}/settlements",
            {"request_no": "SET-1"})
        self.assertEqual(status, 201)
        batch = settle["batch"]
        self.assertEqual(batch["status"], "PENDING_PAYMENT")
        self.assertEqual(batch["total_payment"], 12000)  # 8000 + 4000

        # 重复发起返回原批次
        status, replay = self.http.request(
            "POST", f"/api/v1/carriers/{self.carrier['id']}/settlements",
            {"request_no": "SET-1"})
        self.assertEqual(status, 200)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["batch"]["id"], batch["id"])

        # 未决期间不允许再发起
        status, err = self.http.request(
            "POST", f"/api/v1/carriers/{self.carrier['id']}/settlements",
            {"request_no": "SET-2"})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "CARRIER_BATCH_PENDING")

        # 模拟打款端先确定结果，再送达
        status, rec = self.http.request(
            "POST", "/api/v1/mock-payments",
            {"batch_no": batch["batch_no"], "outcome": "success"})
        self.assertEqual(status, 200)
        self.assertEqual(rec["outcome"], "success")
        status, done = self.http.request(
            "POST",
            f"/api/v1/settlement-batches/{batch['id']}/payment-result",
            {"result": "success"})
        self.assertEqual(status, 200)
        self.assertEqual(done["batch"]["status"], "PAID")

        # 入账后逐件已结算
        _, view1 = self.http.request(
            "GET", f"/api/v1/pieces/{p1['id']}/payable")
        self.assertEqual(view1["settled_amount"], 8000)
        self.assertEqual(view1["unpaid"], 0)
        _, view2 = self.http.request(
            "GET", f"/api/v1/pieces/{p2['id']}/payable")
        self.assertEqual(view2["settled_amount"], 4000)

        # 批次明细查询
        status, batches = self.http.request(
            "GET", f"/api/v1/carriers/{self.carrier['id']}/settlement-batches")
        self.assertEqual(status, 200)
        self.assertEqual(len(batches["batches"]), 1)
        status, one = self.http.request(
            "GET", f"/api/v1/settlement-batches/{batch['id']}")
        self.assertEqual(one["status"], "PAID")
        self.assertEqual(len(one["payments"]), 2)

    def test_overpaid_offset_over_http(self):
        """多付抵扣未付：HTTP 全流程。"""
        pa = self._piece("SEAL-A", freight=1000)
        self._deliver([pa["id"]], "RPT-D1")
        _, settle = self.http.request(
            "POST", f"/api/v1/carriers/{self.carrier['id']}/settlements",
            {"request_no": "SET-1"})
        batch = settle["batch"]
        self.http.request("POST", "/api/v1/mock-payments",
                          {"batch_no": batch["batch_no"], "outcome": "success"})
        self.http.request(
            "POST",
            f"/api/v1/settlement-batches/{batch['id']}/payment-result",
            {"result": "success"})
        # 打款后调减 → 多付 400
        self.http.request("POST", f"/api/v1/pieces/{pa['id']}/reductions",
                          {"dispute_no": "DSP-1", "amount": 400})
        _, view = self.http.request("GET", f"/api/v1/pieces/{pa['id']}/payable")
        self.assertEqual(view["overpaid"], 400)
        # 新交付 pb → 结算时抵扣
        pb = self._piece("SEAL-B", freight=500)
        self._deliver([pb["id"]], "RPT-D2")
        _, settle2 = self.http.request(
            "POST", f"/api/v1/carriers/{self.carrier['id']}/settlements",
            {"request_no": "SET-2"})
        batch2 = settle2["batch"]
        self.assertEqual(batch2["offsets"], [{
            "unpaid_piece_id": pb["id"], "overpaid_piece_id": pa["id"],
            "amount": 400}])
        self.assertEqual(batch2["payments"],
                         [{"piece_id": pb["id"], "amount": 100}])
        # 承运方汇总
        _, summary = self.http.request(
            "GET", f"/api/v1/carriers/{self.carrier['id']}")
        self.assertEqual(summary["total_unpaid"], 500)
        self.assertEqual(summary["total_overpaid"], 400)
        self.assertEqual(summary["pending_batch_ids"], [batch2["id"]])

    def test_finance_error_mapping_over_http(self):
        p = self._piece("SEAL-1", freight=1000)
        # 未交付就调减 → 404
        status, err = self.http.request(
            "POST", f"/api/v1/pieces/{p['id']}/reductions",
            {"dispute_no": "DSP-1", "amount": 100})
        self.assertEqual(status, 404)
        self.assertEqual(err["error"]["code"], "PAYABLE_NOT_FOUND")
        # 交付后调减超上限 → 422
        self._deliver([p["id"]], "RPT-D1")
        status, err = self.http.request(
            "POST", f"/api/v1/pieces/{p['id']}/reductions",
            {"dispute_no": "DSP-1", "amount": 1001})
        self.assertEqual(status, 422)
        self.assertEqual(err["error"]["code"], "REDUCTION_EXCEEDS_AGREED")
        # 金额非法 → 400
        status, err = self.http.request(
            "POST", f"/api/v1/pieces/{p['id']}/reductions",
            {"dispute_no": "DSP-1", "amount": -5})
        self.assertEqual(status, 400)
        self.assertEqual(err["error"]["code"], "INVALID_AMOUNT")
        # 未知批次 → 404
        status, err = self.http.request(
            "GET", "/api/v1/settlement-batches/batch_none")
        self.assertEqual(status, 404)
        # 未知承运方 → 404
        status, err = self.http.request(
            "POST", "/api/v1/carriers/carr_none/settlements",
            {"request_no": "SET-X"})
        self.assertEqual(status, 404)

    def test_delivery_rejected_without_carrier_over_http(self):
        # car2 未登记承运方
        _, car2 = self.http.request("POST", "/api/v1/cars", {"code": "C002"})
        _, drv2 = self.http.request(
            "POST", "/api/v1/drivers",
            {"name": "钱司机", "car_id": car2["id"]})
        _, p = self.http.request("POST", "/api/v1/pieces", {
            "waybill_id": self.wb["id"], "seal_no": "SEAL-9",
            "car_id": car2["id"]})
        self.http.request("POST", f"/api/v1/pieces/{p['id']}/freight",
                          {"amount": 1000})
        status, err = self.http.request(
            "POST", "/api/v1/deliveries",
            {"piece_ids": [p["id"]], "report_id": "RPT-D-BAD"},
            driver_id=drv2["id"])
        self.assertEqual(status, 422)
        self.assertEqual(err["error"]["code"], "CAR_NO_CARRIER")

    def test_mock_payment_query_over_http(self):
        p = self._piece("SEAL-1", freight=2000)
        self._deliver([p["id"]], "RPT-D1")
        _, settle = self.http.request(
            "POST", f"/api/v1/carriers/{self.carrier['id']}/settlements",
            {"request_no": "SET-1"})
        batch = settle["batch"]
        # 打款端记录：已请求、未确定
        status, rec = self.http.request(
            "GET", f"/api/v1/mock-payments/{batch['batch_no']}")
        self.assertEqual(status, 200)
        self.assertEqual(rec["amount"], 2000)
        self.assertIsNone(rec["outcome"])
        # collect：结果未确定 → 仍在途
        status, got = self.http.request(
            "POST", f"/api/v1/settlement-batches/{batch['id']}/collect", {})
        self.assertEqual(status, 200)
        self.assertFalse(got["collected"])
        # 打款端确定失败 → collect 收尾
        self.http.request("POST", "/api/v1/mock-payments",
                          {"batch_no": batch["batch_no"],
                           "outcome": "failure"})
        status, got = self.http.request(
            "POST", f"/api/v1/settlement-batches/{batch['id']}/collect", {})
        self.assertTrue(got["collected"])
        self.assertEqual(got["batch"]["status"], "FAILED")
        _, view = self.http.request("GET", f"/api/v1/pieces/{p['id']}/payable")
        self.assertEqual(view["settled_amount"], 0)

    def test_mock_payments_list_and_unknown_path(self):
        # 同路径不同方法都能路由（回归：GET 曾被先注册的 POST 路由挡成 405）
        self.http.request("POST", "/api/v1/mock-payments",
                          {"batch_no": "PB-LIST-1", "outcome": "success"})
        status, listing = self.http.request("GET", "/api/v1/mock-payments")
        self.assertEqual(status, 200)
        self.assertEqual([r["batch_no"] for r in listing["records"]],
                         ["PB-LIST-1"])
        # 未知路径 → 404 而不是挂起
        status, err = self.http.request("GET", "/api/v1/no-such-path")
        self.assertEqual(status, 404)
        self.assertEqual(err["error"]["code"], "ROUTE_NOT_FOUND")


if __name__ == "__main__":
    unittest.main(verbosity=2)
