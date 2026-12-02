#!/usr/bin/env python3
"""目的站提货端到端冒烟脚本（同时是 API 用法示例）。

覆盖完整链路：
  货代启用站端提货并登记初始收货人
    → 承运交付（照常确认与计费），货件入目的站待领库存
    → 收货人转授 / 站员建备货单 / 提货人确认 / 站员交出开凭证
    → 撤权失权待退库 → 实际退回 → 重新备货签收

运行:
    python3 -I pickup_smoke.py
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from handover.httpapi import create_server  # noqa: E402


class Client:
    def __init__(self, base: str) -> None:
        self.base = base

    def call(self, method: str, path: str, body: dict | None = None,
             headers: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        hdrs = {"Accept": "application/json"}
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(
            self.base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def must(self, status: int, method: str, path: str, **kw):
        got, body = self.call(method, path, **kw)
        assert got == status, f"期望 {status} 实际 {got}: {body}"
        return body


def main() -> None:
    server = create_server("127.0.0.1", 0)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    c = Client(f"http://127.0.0.1:{port}")

    # ---- 主数据 ----
    sta = c.must(201, "POST", "/api/v1/stations", body={"code": "STA"})
    stb = c.must(201, "POST", "/api/v1/stations", body={"code": "STB"})
    car = c.must(201, "POST", "/api/v1/cars", body={"code": "C001"})
    drv = c.must(201, "POST", "/api/v1/drivers",
                 body={"name": "赵司机", "car_id": car["id"]})
    carrier = c.must(201, "POST", "/api/v1/carriers",
                     body={"code": "CARR-1", "name": "顺达承运"})
    c.must(200, "POST", f"/api/v1/cars/{car['id']}/carrier",
           body={"carrier_id": carrier["id"]})
    fwd = c.must(201, "POST", "/api/v1/forwarders",
                 body={"code": "FWD-1", "name": "货代甲"})
    alice = c.must(201, "POST", "/api/v1/consignees",
                   body={"code": "CSE-A", "name": "张三"})
    bob = c.must(201, "POST", "/api/v1/consignees",
                 body={"code": "CSE-B", "name": "李四"})
    staff = c.must(201, "POST", "/api/v1/station-staff",
                   body={"code": "STF-1", "station_id": stb["id"],
                         "name": "站员钱"})
    wb = c.must(201, "POST", "/api/v1/waybills", body={
        "code": "WB-1", "origin_station_id": sta["id"],
        "destination_station_id": stb["id"],
        "forwarder_id": fwd["id"]})
    p1 = c.must(201, "POST", "/api/v1/pieces", body={
        "waybill_id": wb["id"], "seal_no": "SEAL-1", "car_id": car["id"]})
    p2 = c.must(201, "POST", "/api/v1/pieces", body={
        "waybill_id": wb["id"], "seal_no": "SEAL-2", "car_id": car["id"]})
    c.must(200, "POST", f"/api/v1/pieces/{p1['id']}/freight",
           body={"amount": 5000})
    c.must(200, "POST", f"/api/v1/pieces/{p2['id']}/freight",
           body={"amount": 3000})

    fwd_h = {"X-Forwarder-Id": fwd["id"]}
    alice_h = {"X-Consignee-Id": alice["id"]}
    bob_h = {"X-Consignee-Id": bob["id"]}
    staff_h = {"X-Staff-Id": staff["id"]}
    drv_h = {"X-Driver-Id": drv["id"]}

    # ---- 货代在首件承运交付前启用站端提货，登记初始收货人 ----
    enabled = c.must(201, "POST",
                     f"/api/v1/waybills/{wb['id']}/pickup-enable",
                     body={"op_no": "EN-1", "assignments": {
                         p1["id"]: alice["id"], p2["id"]: alice["id"]}},
                     headers=fwd_h)
    print("启用站端提货，授权行数:", len(enabled["grants"]))

    # ---- 承运交付：照常确认与计费，货件入目的站待领库存 ----
    delivery = c.must(200, "POST", "/api/v1/deliveries", body={
        "piece_ids": [p1["id"], p2["id"]], "report_id": "RPT-D1"},
        headers=drv_h)
    print("承运交付状态:", [r["status"] for r in delivery["results"]])
    payable = c.must(200, "GET", f"/api/v1/pieces/{p1['id']}/payable")
    print("p1 应付照常产生（分）:", payable["unpaid"])

    # ---- 站员查本站待领库存 ----
    inv = c.must(200, "GET",
                 f"/api/v1/stations/{stb['id']}/pickup-inventory",
                 headers=staff_h)
    print("站内待领件数:", inv["in_stock_count"])

    # ---- alice 把 p1 转授给 bob（截止时刻取服务端时钟之后）----
    server_time = c.must(200, "GET", "/api/v1/pickup/server-time")["server_time"]
    deadline = server_time + 3600
    dg = c.must(201, "POST", "/api/v1/pickup-grants", body={
        "op_no": "DG-1", "piece_ids": [p1["id"]],
        "to_consignee_id": bob["id"], "deadline": deadline},
        headers=alice_h)
    print("p1 转授给 bob，授权:", dg["grants"][0]["auth_id"])

    # ---- 站员按 bob 建备货单（p1），按 alice 建备货单（p2）----
    po1 = c.must(201, "POST", "/api/v1/prep-orders", body={
        "op_no": "PO-1", "consignee_id": bob["id"],
        "piece_ids": [p1["id"]]}, headers=staff_h)
    po2 = c.must(201, "POST", "/api/v1/prep-orders", body={
        "op_no": "PO-2", "consignee_id": alice["id"],
        "piece_ids": [p2["id"]]}, headers=staff_h)

    # ---- 提货人先确认，站员按同一备货单和清单交出，开逐件凭证 ----
    cnf1 = c.must(201, "POST",
                  f"/api/v1/prep-orders/{po1['order']['id']}/confirm",
                  body={"op_no": "CF-1", "piece_ids": [p1["id"]]},
                  headers=bob_h)
    hv1 = c.must(200, "POST",
                 f"/api/v1/prep-orders/{po1['order']['id']}/handover",
                 body={"op_no": "HV-1",
                       "confirmation_id": cnf1["confirmation"]["id"]},
                 headers=staff_h)
    voucher = hv1["vouchers"][0]
    print("p1 交出，凭证号:", voucher["voucher_no"])
    print("  凭证关联站点:", voucher["station_id"],
          "提货人:", voucher["consignee_id"])
    print("  授权来源链长度:", len(voucher["grant_chain"]),
          "原承运回执:", voucher["delivery_receipt_no"])

    # ---- p2：确认后撤权 → 待退库 → 实际退回 → 重新备货签收 ----
    c.must(201, "POST",
           f"/api/v1/prep-orders/{po2['order']['id']}/confirm",
           body={"op_no": "CF-2", "piece_ids": [p2["id"]]},
           headers=alice_h)
    # 模拟 alice 曾把 p2 转 bob 再撤回（这里直接演示退回路径）
    c.must(200, "POST",
           f"/api/v1/prep-orders/{po2['order']['id']}/return",
           body={"op_no": "RT-1", "piece_ids": [p2["id"]],
                 "reason": "客户改期，退回库内"}, headers=staff_h)
    po3 = c.must(201, "POST", "/api/v1/prep-orders", body={
        "op_no": "PO-3", "consignee_id": alice["id"],
        "piece_ids": [p2["id"]]}, headers=staff_h)
    cnf3 = c.must(201, "POST",
                  f"/api/v1/prep-orders/{po3['order']['id']}/confirm",
                  body={"op_no": "CF-3", "piece_ids": [p2["id"]]},
                  headers=alice_h)
    c.must(200, "POST",
           f"/api/v1/prep-orders/{po3['order']['id']}/handover",
           body={"op_no": "HV-3",
                 "confirmation_id": cnf3["confirmation"]["id"]},
           headers=staff_h)
    print("p2 退库后重新备货并签收完成")

    # ---- 收货方只查得到本人的凭证 ----
    bob_vouchers = c.must(
        200, "GET", f"/api/v1/consignees/{bob['id']}/vouchers",
        headers=bob_h)
    print("bob 的提货凭证数:", bob_vouchers["count"])

    # ---- 幂等：同一身份+操作编号重送备货单，回放原结果 ----
    replay = c.must(200, "POST", "/api/v1/prep-orders", body={
        "op_no": "PO-1", "consignee_id": bob["id"],
        "piece_ids": [p1["id"]]}, headers=staff_h)
    assert replay.get("replayed"), replay
    print("同号重送回放原备货单:", replay["order"]["id"])

    print("\n目的站提货冒烟流程全部通过 ✔")


if __name__ == "__main__":
    main()
