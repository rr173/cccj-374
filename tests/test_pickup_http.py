"""目的站提货 HTTP 端到端测试（真实 socket，走 JSON over HTTP）。"""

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
                headers: dict | None = None):
        # 注意：header 字典必须走 headers 关键字；GET 调用若把 header 误传到
        # body 位置会被当成请求体序列化，服务端将读不到身份头。
        data = None
        hdrs = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(
            self.base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class PickupHTTPTestBase(unittest.TestCase):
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
        _, self.sta = self.http.request("POST", "/api/v1/stations", {"code": "STA"})
        _, self.stb = self.http.request("POST", "/api/v1/stations", {"code": "STB"})
        _, self.car = self.http.request("POST", "/api/v1/cars", {"code": "C1"})
        _, self.drv = self.http.request(
            "POST", "/api/v1/drivers",
            {"name": "赵司机", "car_id": self.car["id"]})
        _, self.fwd = self.http.request(
            "POST", "/api/v1/forwarders", {"code": "FWD-1", "name": "货代甲"})
        _, self.fwd2 = self.http.request(
            "POST", "/api/v1/forwarders", {"code": "FWD-2"})
        _, self.alice = self.http.request(
            "POST", "/api/v1/consignees", {"code": "CSE-A", "name": "张三"})
        _, self.bob = self.http.request(
            "POST", "/api/v1/consignees", {"code": "CSE-B", "name": "李四"})
        _, self.carol = self.http.request(
            "POST", "/api/v1/consignees", {"code": "CSE-C"})
        _, self.staff = self.http.request(
            "POST", "/api/v1/station-staff",
            {"code": "STF-1", "station_id": self.stb["id"], "name": "站员钱"})
        _, self.wb = self.http.request("POST", "/api/v1/waybills", {
            "code": "WB-1", "origin_station_id": self.sta["id"],
            "destination_station_id": self.stb["id"],
            "forwarder_id": self.fwd["id"]})
        self.pieces = []
        for seal in ("SEAL-1", "SEAL-2"):
            _, piece = self.http.request("POST", "/api/v1/pieces", {
                "waybill_id": self.wb["id"], "seal_no": seal,
                "car_id": self.car["id"]})
            self.pieces.append(piece)
        self.p1, self.p2 = self.pieces

    # 身份头快捷方式
    def as_forwarder(self, who=None):
        return {"X-Forwarder-Id": (who or self.fwd)["id"]}

    def as_consignee(self, who):
        return {"X-Consignee-Id": who["id"]}

    def as_staff(self, who=None):
        return {"X-Staff-Id": (who or self.staff)["id"]}

    def enable(self, op_no="EN-1", headers=None, body_extra=None):
        body = {
            "op_no": op_no,
            "assignments": {p["id"]: self.alice["id"] for p in self.pieces},
        }
        if body_extra:
            body.update(body_extra)
        return self.http.request(
            "POST", f"/api/v1/waybills/{self.wb['id']}/pickup-enable",
            body, headers=headers or self.as_forwarder())

    def deliver(self, report_id="RPT-D1"):
        return self.http.request(
            "POST", "/api/v1/deliveries",
            {"piece_ids": [p["id"] for p in self.pieces], "report_id": report_id},
            headers={"X-Driver-Id": self.drv["id"]})


class TestPickupHTTPFlow(PickupHTTPTestBase):
    def test_full_pickup_lifecycle_over_http(self):
        # 启用
        status, en = self.enable()
        self.assertEqual(status, 201)
        self.assertEqual(len(en["grants"]), 2)
        # 同号重送回放
        status2, en2 = self.enable()
        self.assertEqual(status2, 200)
        self.assertTrue(en2["replayed"])
        self.assertEqual(en["auth_id"], en2["auth_id"])

        # 承运交付 → 待领库存
        status, delivery = self.deliver()
        self.assertEqual(status, 200)
        self.assertEqual({r["status"] for r in delivery["results"]},
                         {"AWAITING_PICKUP"})

        # 站员查库存：两件在库
        status, inv = self.http.request(
            "GET", f"/api/v1/stations/{self.stb['id']}/pickup-inventory",
            headers=self.as_staff())
        self.assertEqual(status, 200)
        self.assertEqual(inv["in_stock_count"], 2)

        # 收货人查本人有权领取的件
        status, mine = self.http.request(
            "GET", f"/api/v1/consignees/{self.alice['id']}/pickup-pieces",
            headers=self.as_consignee(self.alice))
        self.assertEqual(mine["count"], 2)

        # 建备货单
        status, po = self.http.request(
            "POST", "/api/v1/prep-orders", {
                "op_no": "PO-1", "consignee_id": self.alice["id"],
                "piece_ids": [self.p1["id"], self.p2["id"]]},
            headers=self.as_staff())
        self.assertEqual(status, 201)
        oid = po["order"]["id"]

        # 提货人确认本批
        status, cnf = self.http.request(
            "POST", f"/api/v1/prep-orders/{oid}/confirm", {
                "op_no": "CF-1",
                "piece_ids": [self.p1["id"], self.p2["id"]]},
            headers=self.as_consignee(self.alice))
        self.assertEqual(status, 201)
        cnf_id = cnf["confirmation"]["id"]

        # 站员交出，取得逐件凭证
        status, hv = self.http.request(
            "POST", f"/api/v1/prep-orders/{oid}/handover", {
                "op_no": "HV-1", "confirmation_id": cnf_id},
            headers=self.as_staff())
        self.assertEqual(status, 200)
        self.assertEqual(len(hv["vouchers"]), 2)
        voucher = hv["vouchers"][0]
        self.assertEqual(voucher["station_id"], self.stb["id"])
        self.assertEqual(voucher["consignee_id"], self.alice["id"])
        self.assertTrue(voucher["delivery_receipt_no"])
        self.assertTrue(voucher["grant_chain"])

        # 凭证可按编号查询，且在站端/收货人留档
        status, got = self.http.request(
            "GET", f"/api/v1/pickup-vouchers/{voucher['voucher_no']}")
        self.assertEqual(status, 200)
        self.assertEqual(got["piece_id"], voucher["piece_id"])
        status, sv = self.http.request(
            "GET", f"/api/v1/stations/{self.stb['id']}/pickup-vouchers",
            headers=self.as_staff())
        self.assertEqual(sv["count"], 2)
        status, cv = self.http.request(
            "GET", f"/api/v1/consignees/{self.alice['id']}/vouchers",
            headers=self.as_consignee(self.alice))
        self.assertEqual(cv["count"], 2)

        # 货件终态 PICKED_UP，备货单完结
        status, ov = self.http.request(
            "GET", f"/api/v1/prep-orders/{oid}")
        self.assertEqual(ov["status"], "COMPLETED")
        status, pv = self.http.request(
            "GET", f"/api/v1/pieces/{self.p1['id']}/pickup")
        self.assertEqual(pv["custody"], "PICKED_UP")

    def test_delegation_revocation_and_pending_return(self):
        self.enable()
        self.deliver()
        # 服务端时刻
        status, st = self.http.request("GET", "/api/v1/pickup/server-time")
        self.assertEqual(status, 200)
        deadline = st["server_time"] + 3600

        # alice 转授 p1 给 bob
        status, dg = self.http.request(
            "POST", "/api/v1/pickup-grants", {
                "op_no": "DG-1", "piece_ids": [self.p1["id"]],
                "to_consignee_id": self.bob["id"], "deadline": deadline},
            headers=self.as_consignee(self.alice))
        self.assertEqual(status, 201)
        auth_id = dg["grants"][0]["auth_id"]

        # bob 建备货单并确认
        status, po = self.http.request(
            "POST", "/api/v1/prep-orders", {
                "op_no": "PO-1", "consignee_id": self.bob["id"],
                "piece_ids": [self.p1["id"]]},
            headers=self.as_staff())
        oid = po["order"]["id"]
        self.http.request(
            "POST", f"/api/v1/prep-orders/{oid}/confirm", {
                "op_no": "CF-1", "piece_ids": [self.p1["id"]]},
            headers=self.as_consignee(self.bob))

        # alice 撤回
        status, rv = self.http.request(
            "POST", f"/api/v1/pickup-grants/{auth_id}/revoke",
            {"op_no": "RV-1"}, headers=self.as_consignee(self.alice))
        self.assertEqual(status, 200)
        self.assertEqual(rv["affected_piece_ids"], [self.p1["id"]])

        # 备货行待退库、确认作废
        status, ov = self.http.request(
            "GET", f"/api/v1/prep-orders/{oid}")
        self.assertEqual(ov["lines"][0]["status"], "PENDING_RETURN")
        self.assertIsNone(ov["lines"][0]["confirmation_id"])
        # 权利回到 alice
        status, mine = self.http.request(
            "GET", f"/api/v1/consignees/{self.alice['id']}/pickup-pieces",
            headers=self.as_consignee(self.alice))
        self.assertIn(self.p1["id"], [p["piece_id"] for p in mine["pieces"]])

        # 站员实际退回后才能再次备货
        status, rt = self.http.request(
            "POST", f"/api/v1/prep-orders/{oid}/return", {
                "op_no": "RT-1", "piece_ids": [self.p1["id"]],
                "reason": "失权退库"},
            headers=self.as_staff())
        self.assertEqual(status, 200)
        status, po2 = self.http.request(
            "POST", "/api/v1/prep-orders", {
                "op_no": "PO-2", "consignee_id": self.alice["id"],
                "piece_ids": [self.p1["id"]]},
            headers=self.as_staff())
        self.assertEqual(status, 201)

    def test_identity_headers_required_and_correspondence(self):
        # 缺货代身份 → 401
        status, err = self.http.request(
            "POST", f"/api/v1/waybills/{self.wb['id']}/pickup-enable",
            {"op_no": "EN-X",
             "assignments": {p["id"]: self.alice["id"] for p in self.pieces}})
        self.assertEqual(status, 401)
        self.assertEqual(err["error"]["code"], "FORWARDER_REQUIRED")

        # 货代与运单不符 → 409
        status, err = self.enable(
            op_no="EN-X", headers=self.as_forwarder(self.fwd2))
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "FORWARDER_WAYBILL_MISMATCH")

        self.enable()
        self.deliver()
        # 缺提货人身份转授 → 401
        status, err = self.http.request(
            "POST", "/api/v1/pickup-grants", {
                "op_no": "DG-X", "piece_ids": [self.p1["id"]],
                "to_consignee_id": self.bob["id"],
                "deadline": 9_999_999_999.0})
        self.assertEqual(status, 401)
        self.assertEqual(err["error"]["code"], "CONSIGNEE_REQUIRED")

        # 缺站员身份建备货单 → 401
        status, err = self.http.request(
            "POST", "/api/v1/prep-orders", {
                "op_no": "PO-X", "consignee_id": self.alice["id"],
                "piece_ids": [self.p1["id"]]})
        self.assertEqual(status, 401)
        self.assertEqual(err["error"]["code"], "STAFF_REQUIRED")

    def test_op_no_conflict_and_replay_over_http(self):
        self.enable()
        self.deliver()
        body = {"op_no": "OP-SAME", "consignee_id": self.alice["id"],
                "piece_ids": [self.p1["id"]]}
        s1, r1 = self.http.request(
            "POST", "/api/v1/prep-orders", body, headers=self.as_staff())
        self.assertEqual(s1, 201)
        # 同号同内容回放
        s2, r2 = self.http.request(
            "POST", "/api/v1/prep-orders", body, headers=self.as_staff())
        self.assertEqual(s2, 200)
        self.assertTrue(r2["replayed"])
        # 同号改内容 → 409
        body_bad = dict(body)
        body_bad["piece_ids"] = [self.p2["id"]]
        s3, err = self.http.request(
            "POST", "/api/v1/prep-orders", body_bad, headers=self.as_staff())
        self.assertEqual(s3, 409)
        self.assertEqual(err["error"]["code"], "PICKUP_OP_CONFLICT")

    def test_batch_handover_atomic_reject_on_lapsed_right(self):
        self.enable()
        self.deliver()
        status, st = self.http.request("GET", "/api/v1/pickup/server-time")
        deadline = st["server_time"] + 3600
        # alice 把两件都转授 bob
        self.http.request("POST", "/api/v1/pickup-grants", {
            "op_no": "DG-1", "piece_ids": [self.p1["id"], self.p2["id"]],
            "to_consignee_id": self.bob["id"], "deadline": deadline},
            headers=self.as_consignee(self.alice))
        status, po = self.http.request(
            "POST", "/api/v1/prep-orders", {
                "op_no": "PO-1", "consignee_id": self.bob["id"],
                "piece_ids": [self.p1["id"], self.p2["id"]]},
            headers=self.as_staff())
        oid = po["order"]["id"]
        self.http.request(
            "POST", f"/api/v1/prep-orders/{oid}/confirm", {
                "op_no": "CF-1",
                "piece_ids": [self.p1["id"], self.p2["id"]]},
            headers=self.as_consignee(self.bob))
        # bob 把 p1 再转 carol（备货后失权）
        self.http.request("POST", "/api/v1/pickup-grants", {
            "op_no": "DG-2", "piece_ids": [self.p1["id"]],
            "to_consignee_id": self.carol["id"], "deadline": deadline - 100},
            headers=self.as_consignee(self.bob))
        # 用首次确认 id 交出（清单含失权件）→ 409 整批拒绝
        status, err = self.http.request(
            "POST", f"/api/v1/prep-orders/{oid}/handover", {
                "op_no": "HV-1",
                "confirmation_id": self._first_confirmation(oid)},
            headers=self.as_staff())
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "PICKUP_RIGHT_LAPSED")
        # 没有凭证产生、没有件被交出
        status, cv = self.http.request(
            "GET", f"/api/v1/consignees/{self.bob['id']}/vouchers",
            headers=self.as_consignee(self.bob))
        self.assertEqual(cv["count"], 0)

    def _first_confirmation(self, oid: str) -> str:
        status, ov = self.http.request(
            "GET", f"/api/v1/prep-orders/{oid}")
        return next(l["confirmation_id"] for l in ov["lines"]
                    if l["confirmation_id"])

    def test_consignee_cannot_see_others_data(self):
        self.enable()
        self.deliver()
        self.http.request("POST", "/api/v1/pickup-grants", {
            "op_no": "DG-1", "piece_ids": [self.p1["id"]],
            "to_consignee_id": self.bob["id"],
            "deadline": 9_999_999_999.0},
            headers=self.as_consignee(self.alice))
        # bob 只看到 p1
        status, bob = self.http.request(
            "GET", f"/api/v1/consignees/{self.bob['id']}/pickup-pieces",
            headers=self.as_consignee(self.bob))
        self.assertEqual({p["piece_id"] for p in bob["pieces"]},
                         {self.p1["id"]})
        # alice 只剩 p2
        status, alice = self.http.request(
            "GET", f"/api/v1/consignees/{self.alice['id']}/pickup-pieces",
            headers=self.as_consignee(self.alice))
        self.assertEqual({p["piece_id"] for p in alice["pieces"]},
                         {self.p2["id"]})
        # bob 的备货单 alice 查不到（按身份过滤）
        self.http.request("POST", "/api/v1/prep-orders", {
            "op_no": "PO-1", "consignee_id": self.bob["id"],
            "piece_ids": [self.p1["id"]]}, headers=self.as_staff())
        status, orders = self.http.request(
            "GET", f"/api/v1/consignees/{self.alice['id']}/prep-orders",
            headers=self.as_consignee(self.alice))
        self.assertEqual(orders["count"], 0)

    def test_consignee_cannot_query_others_identity(self):
        self.enable()
        self.deliver()
        # alice 持本人身份头去查 bob 的数据 → 403
        status, err = self.http.request(
            "GET", f"/api/v1/consignees/{self.bob['id']}/pickup-pieces",
            headers=self.as_consignee(self.alice))
        self.assertEqual(status, 403)
        self.assertEqual(err["error"]["code"], "CONSIGNEE_FORBIDDEN")
        status, err = self.http.request(
            "GET", f"/api/v1/consignees/{self.bob['id']}/vouchers",
            headers=self.as_consignee(self.alice))
        self.assertEqual(status, 403)
        # 缺提货人身份 → 401
        status, err = self.http.request(
            "GET", f"/api/v1/consignees/{self.bob['id']}/pickup-pieces")
        self.assertEqual(status, 401)
        self.assertEqual(err["error"]["code"], "CONSIGNEE_REQUIRED")


class TestPickupPersistenceHTTP(PickupHTTPTestBase):
    def test_state_survives_restart(self):
        import os
        import tempfile

        from handover.persistence import JsonFileStore
        from handover.service import HandoverService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "pickup.json")

        # 用带持久化的服务重建一台服务器
        self.server.shutdown()
        self.thread.join(timeout=5)
        store = JsonFileStore(path)
        service = HandoverService(store=store)
        server2 = create_server("127.0.0.1", 0, service=service)
        port2 = server2.server_address[1]
        t2 = threading.Thread(target=server2.serve_forever, daemon=True)
        t2.start()
        self.addCleanup(lambda: (server2.shutdown(), server2.server_close()))
        http2 = HttpClient(f"http://127.0.0.1:{port2}")

        def call(method, url, body=None, headers=None):
            return http2.request(method, url, body, headers)

        # 主数据 + 启用 + 交付 + 备货 + 确认（不交），然后重启
        sta = call("POST", "/api/v1/stations", {"code": "STA"})[1]
        stb = call("POST", "/api/v1/stations", {"code": "STB"})[1]
        car = call("POST", "/api/v1/cars", {"code": "C1"})[1]
        drv = call("POST", "/api/v1/drivers",
                   {"name": "d", "car_id": car["id"]})[1]
        fwd = call("POST", "/api/v1/forwarders", {"code": "F"})[1]
        alice = call("POST", "/api/v1/consignees", {"code": "A"})[1]
        staff = call("POST", "/api/v1/station-staff",
                     {"code": "S", "station_id": stb["id"]})[1]
        wb = call("POST", "/api/v1/waybills", {
            "code": "WB", "origin_station_id": sta["id"],
            "destination_station_id": stb["id"],
            "forwarder_id": fwd["id"]})[1]
        piece = call("POST", "/api/v1/pieces", {
            "waybill_id": wb["id"], "seal_no": "X1",
            "car_id": car["id"]})[1]
        call("POST", f"/api/v1/waybills/{wb['id']}/pickup-enable",
             {"op_no": "EN-1", "assignments": {piece["id"]: alice["id"]}},
             {"X-Forwarder-Id": fwd["id"]})
        call("POST", "/api/v1/deliveries",
             {"piece_ids": [piece["id"]], "report_id": "RPT-1"},
             {"X-Driver-Id": drv["id"]})
        po = call("POST", "/api/v1/prep-orders", {
            "op_no": "PO-1", "consignee_id": alice["id"],
            "piece_ids": [piece["id"]]},
            {"X-Staff-Id": staff["id"]})[1]
        call("POST", f"/api/v1/prep-orders/{po['order']['id']}/confirm",
             {"op_no": "CF-1", "piece_ids": [piece["id"]]},
             {"X-Consignee-Id": alice["id"]})

        # 重启：同路径新服务实例
        service3 = HandoverService(store=JsonFileStore(path))
        server3 = create_server("127.0.0.1", 0, service=service3)
        port3 = server3.server_address[1]
        t3 = threading.Thread(target=server3.serve_forever, daemon=True)
        t3.start()
        self.addCleanup(lambda: (server3.shutdown(), server3.server_close()))
        http3 = HttpClient(f"http://127.0.0.1:{port3}")

        # 备货单与确认状态恢复，可继续交出
        status, ov = http3.request(
            "GET", f"/api/v1/prep-orders/{po['order']['id']}")
        self.assertEqual(ov["lines"][0]["status"], "CONFIRMED")
        cnf_id = ov["lines"][0]["confirmation_id"]
        status, hv = http3.request(
            "POST", f"/api/v1/prep-orders/{po['order']['id']}/handover",
            {"op_no": "HV-1", "confirmation_id": cnf_id},
            {"X-Staff-Id": staff["id"]})
        self.assertEqual(status, 200)
        self.assertEqual(len(hv["vouchers"]), 1)
        # 再重启：终态保持，同一 op_no 重送不重复交出
        service4 = HandoverService(store=JsonFileStore(path))
        server4 = create_server("127.0.0.1", 0, service=service4)
        port4 = server4.server_address[1]
        t4 = threading.Thread(target=server4.serve_forever, daemon=True)
        t4.start()
        self.addCleanup(lambda: (server4.shutdown(), server4.server_close()))
        http4 = HttpClient(f"http://127.0.0.1:{port4}")
        status, pv = http4.request(
            "GET", f"/api/v1/pieces/{piece['id']}/pickup")
        self.assertEqual(pv["custody"], "PICKED_UP")
        status, vouchers = http4.request(
            "GET", f"/api/v1/stations/{stb['id']}/pickup-vouchers",
            headers={"X-Staff-Id": staff["id"]})
        self.assertEqual(vouchers["count"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
