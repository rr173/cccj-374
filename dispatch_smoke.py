#!/usr/bin/env python3
"""调度订舱端到端示例：发布车次 → 订舱 → 发车/到站 → 停运改签 → 交付。

也可作为调度 API 用法示例阅读。运行:
    python3 -I dispatch_smoke.py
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
        self.op = 0

    def call(self, method: str, path: str, body: dict | None = None,
             driver: str | None = None):
        headers = {"Content-Type": "application/json"}
        if driver:
            headers["X-Driver-Id"] = driver
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def must(self, status: int, method: str, path: str, **kw):
        got, body = self.call(method, path, **kw)
        assert got == status, f"期望 {status} 实际 {got}: {body}"
        return body

    def op_no(self) -> str:
        self.op += 1
        return f"OP-{self.op}"


def main() -> None:
    server = create_server("127.0.0.1", 0)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    c = Client(f"http://127.0.0.1:{port}")

    # ---------- 既有主数据与交接流程 ----------
    sta = c.must(201, "POST", "/api/v1/stations", body={"code": "STA"})
    stb = c.must(201, "POST", "/api/v1/stations", body={"code": "STB"})
    stc = c.must(201, "POST", "/api/v1/stations", body={"code": "STC"})
    car1 = c.must(201, "POST", "/api/v1/cars", body={"code": "C001"})
    car2 = c.must(201, "POST", "/api/v1/cars", body={"code": "C002"})
    car3 = c.must(201, "POST", "/api/v1/cars", body={"code": "C003"})
    drv1 = c.must(201, "POST", "/api/v1/drivers",
                  body={"name": "赵司机", "car_id": car1["id"]})
    drv2 = c.must(201, "POST", "/api/v1/drivers",
                  body={"name": "钱司机", "car_id": car2["id"]})
    drv3 = c.must(201, "POST", "/api/v1/drivers",
                  body={"name": "孙司机", "car_id": car3["id"]})
    wb = c.must(201, "POST", "/api/v1/waybills", body={
        "code": "WB-1", "origin_station_id": sta["id"],
        "destination_station_id": stc["id"]})

    def stage_piece(seal: str):
        """登记货件并卸到 A 站待装（既有交接流程）。"""
        piece = c.must(201, "POST", "/api/v1/pieces", body={
            "waybill_id": wb["id"], "seal_no": seal, "car_id": car1["id"]})
        doc = c.must(201, "POST", "/api/v1/handover-docs", body={
            "station_id": sta["id"], "from_car_id": car1["id"],
            "to_car_id": car2["id"], "piece_ids": [piece["id"]]})
        c.must(200, "POST", f"/api/v1/handover-docs/{doc['id']}/unload",
               body={"piece_ids": [piece["id"]],
                     "report_id": f"RPT-U-{seal}"}, driver=drv1["id"])
        c.must(200, "POST", f"/api/v1/handover-docs/{doc['id']}/cancel",
               body={"reason": "卸下待装"})
        return piece

    p1 = stage_piece("SEAL-1")
    p2 = stage_piece("SEAL-2")
    print("1) 两件货已在 A 站待装（运单 WB-1：A → C）")

    # ---------- 发布车次（营业时刻为整数分钟，单调不减） ----------
    g1 = c.must(201, "POST", "/api/v1/dispatch/trains", body={
        "op_no": c.op_no(), "business_time": 0, "train_no": "G1",
        "car_id": car1["id"], "origin_station_id": sta["id"],
        "dest_station_id": stb["id"], "planned_departure": 10,
        "planned_arrival": 50, "capacity": 2})["train"]
    g2 = c.must(201, "POST", "/api/v1/dispatch/trains", body={
        "op_no": c.op_no(), "business_time": 0, "train_no": "G2",
        "car_id": car2["id"], "origin_station_id": stb["id"],
        "dest_station_id": stc["id"], "planned_departure": 65,
        "planned_arrival": 90, "capacity": 1})["train"]
    print("2) 已发布车次 G1（A→B，10:50）与 G2（B→C，65:90，容量 1）")

    # ---------- 订舱：确认须占住全程每段一个位置 ----------
    bk1 = c.must(201, "POST", "/api/v1/dispatch/bookings", body={
        "op_no": c.op_no(), "business_time": 0,
        "piece_id": p1["id"], "latest_arrival": 120})["booking"]
    assert [l["train_no"] for l in bk1["legs"]] == ["G1", "G2"]
    print("3) p1 订舱成功：G1 → G2 联运，最晚到达 120（含等号）")

    # G2 只剩 1 个位置，p2 订舱占不上全程 → 待安排
    bk2 = c.must(201, "POST", "/api/v1/dispatch/bookings", body={
        "op_no": c.op_no(), "business_time": 0,
        "piece_id": p2["id"], "latest_arrival": 120})["booking"]
    assert bk2["status"] == "UNSCHEDULED"
    print("4) p2 因 G2 满员保持待安排（不留半条路线的占位）")

    # 补开车次后为同一订舱重试，保留原时限及受理顺序
    g3 = c.must(201, "POST", "/api/v1/dispatch/trains", body={
        "op_no": c.op_no(), "business_time": 0, "train_no": "G3",
        "car_id": car3["id"], "origin_station_id": stb["id"],
        "dest_station_id": stc["id"], "planned_departure": 70,
        "planned_arrival": 95, "capacity": 1})["train"]
    bk2 = c.must(200, "POST",
                 f"/api/v1/dispatch/bookings/{bk2['id']}/retry",
                 body={"op_no": c.op_no(), "business_time": 0})["booking"]
    assert [l["train_no"] for l in bk2["legs"]] == ["G1", "G3"]
    print("5) 补开 G3 后 p2 重试成功：G1 → G3，原时限与受理顺序不变")

    # ---------- 发车：公布时刻提交实际装走清单，清单随即冻结 ----------
    c.must(200, "POST", f"/api/v1/dispatch/trains/{g1['id']}/depart", body={
        "op_no": c.op_no(), "business_time": 10,
        "piece_ids": [p1["id"], p2["id"]]})
    view = c.must(200, "GET", f"/api/v1/dispatch/pieces/{p1['id']}")
    assert view["actual_position"]["kind"] == "IN_TRANSIT"
    print("6) G1 已发车，p1/p2 在途；实际发车清单冻结不可改")

    # 在途不能提前交付：最终交付资格须来自实际到达
    code, err = c.call("POST", "/api/v1/deliveries",
                       body={"piece_ids": [p1["id"]], "report_id": "RPT-X"},
                       driver=drv1["id"])
    assert code == 409 and err["error"]["code"] == "PIECE_IN_TRANSIT"
    print("7) 在途提前交付被拒:", err["error"]["code"])

    # ---------- 到站：中转件入站待装，实际到达 15 分钟后才能接续 ----------
    c.must(200, "POST", f"/api/v1/dispatch/trains/{g1['id']}/arrive", body={
        "op_no": c.op_no(), "business_time": 50, "actual_arrival": 50})
    view = c.must(200, "GET", f"/api/v1/dispatch/pieces/{p2['id']}")
    assert view["actual_position"]["kind"] == "AT_STATION"
    print("8) G1 实际 50 分到 B 站，p1/p2 入站待装（65 分后方可接续）")

    # ---------- 停运改签：G3 停运，p1 不受影响保留原位，p2 改订 ----------
    result = c.must(200, "POST", f"/api/v1/dispatch/trains/{g3['id']}/cancel",
                    body={"op_no": c.op_no(), "business_time": 55})
    # p1 的 G1→G2 仍可执行，保留原位置；p2 余程失效，
    # G2 又被 p1 占满 → 按受理顺序改订无果，p2 待安排
    assert result["rebooking"]["unscheduled_booking_ids"] == [bk2["id"]]
    bk1 = c.must(200, "GET",
                 f"/api/v1/dispatch/bookings/{bk1['id']}")["booking"]
    assert [l["train_no"] for l in bk1["remaining_legs"]] == ["G2"]
    print("9) G3 停运：p1 保留 G2 原位置；p2 改订无果转待安排")

    # 补开 G4 后 p2 重试成功
    g4 = c.must(201, "POST", "/api/v1/dispatch/trains", body={
        "op_no": c.op_no(), "business_time": 55, "train_no": "G4",
        "car_id": car3["id"], "origin_station_id": stb["id"],
        "dest_station_id": stc["id"], "planned_departure": 75,
        "planned_arrival": 100, "capacity": 1})["train"]
    bk2 = c.must(200, "POST",
                 f"/api/v1/dispatch/bookings/{bk2['id']}/retry",
                 body={"op_no": c.op_no(), "business_time": 55})["booking"]
    assert [l["train_no"] for l in bk2["remaining_legs"]] == ["G4"]
    print("10) 补开 G4 后 p2 重试成功：B → C 改走 G4")

    # ---------- 第二程发车/到站，目的站件留车上等交付 ----------
    c.must(200, "POST", f"/api/v1/dispatch/trains/{g2['id']}/depart", body={
        "op_no": c.op_no(), "business_time": 65, "piece_ids": [p1["id"]]})
    c.must(200, "POST", f"/api/v1/dispatch/trains/{g4['id']}/depart", body={
        "op_no": c.op_no(), "business_time": 75, "piece_ids": [p2["id"]]})
    c.must(200, "POST", f"/api/v1/dispatch/trains/{g2['id']}/arrive", body={
        "op_no": c.op_no(), "business_time": 90, "actual_arrival": 90})
    c.must(200, "POST", f"/api/v1/dispatch/trains/{g4['id']}/arrive", body={
        "op_no": c.op_no(), "business_time": 100, "actual_arrival": 100})
    view = c.must(200, "GET", f"/api/v1/dispatch/pieces/{p1['id']}")
    assert view["waiting"]["reason"] == "AWAITING_DELIVERY"
    assert [r["train_no"] for r in view["rides"]] == ["G1", "G2"]
    print("11) p1/p2 已实际到达 C 站，留车上等交付；p1 已走车次:",
          [r["train_no"] for r in view["rides"]])

    # ---------- 最终交付沿用现有载车/回执/运费规则 ----------
    c.must(200, "POST", "/api/v1/deliveries",
           body={"piece_ids": [p1["id"]], "report_id": "RPT-D1"},
           driver=drv2["id"])
    c.must(200, "POST", "/api/v1/deliveries",
           body={"piece_ids": [p2["id"]], "report_id": "RPT-D2"},
           driver=drv3["id"])
    wb_status = c.must(200, "GET", f"/api/v1/waybills/{wb['id']}/status")
    assert wb_status["complete"]
    print("12) 两件均按原交付操作确认，运单齐套")

    # ---------- 调度写入幂等：同号重送返回原结果 ----------
    again = c.must(200, "POST", "/api/v1/dispatch/trains", body={
        "op_no": "OP-1", "business_time": 0, "train_no": "G1",
        "car_id": car1["id"], "origin_station_id": sta["id"],
        "dest_station_id": stb["id"], "planned_departure": 10,
        "planned_arrival": 50, "capacity": 2})
    assert again["replayed"] is True
    print("13) 同号同内容重送返回原结果（replayed）")

    server.shutdown()
    server.server_close()
    print("\n调度冒烟示例全部通过 ✔")


if __name__ == "__main__":
    main()
