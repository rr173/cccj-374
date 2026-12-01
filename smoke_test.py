#!/usr/bin/env python3
"""端到端冒烟脚本：起服务 → 走完整换挂/补传/冲突/查询 → 关闭。

也可作为 API 用法示例阅读。运行:
    python3 -I smoke_test.py
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from handover.httpapi import create_server  # noqa: E402


class Client:
    def __init__(self, base: str) -> None:
        self.base = base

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


def main() -> None:
    server = create_server("127.0.0.1", 0)
    port = server.server_address[1]
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    c = Client(f"http://127.0.0.1:{port}")

    # 主数据
    sta = c.must(201, "POST", "/api/v1/stations", body={"code": "STA"})
    stb = c.must(201, "POST", "/api/v1/stations", body={"code": "STB"})
    car1 = c.must(201, "POST", "/api/v1/cars", body={"code": "C001"})
    car2 = c.must(201, "POST", "/api/v1/cars", body={"code": "C002"})
    drv1 = c.must(201, "POST", "/api/v1/drivers",
                  body={"name": "赵司机", "car_id": car1["id"]})
    drv2 = c.must(201, "POST", "/api/v1/drivers",
                  body={"name": "钱司机", "car_id": car2["id"]})
    wb = c.must(201, "POST", "/api/v1/waybills", body={
        "code": "WB-1", "origin_station_id": sta["id"],
        "destination_station_id": stb["id"]})
    p1 = c.must(201, "POST", "/api/v1/pieces", body={
        "waybill_id": wb["id"], "seal_no": "SEAL-1", "car_id": car1["id"]})
    p2 = c.must(201, "POST", "/api/v1/pieces", body={
        "waybill_id": wb["id"], "seal_no": "SEAL-2", "car_id": car1["id"]})
    print("1) 主数据登记完成：运单", wb["code"], "含 2 个封签货件")

    # 换挂单 + 卸车（离线补传演示：同一 report_id 两次）
    doc = c.must(201, "POST", "/api/v1/handover-docs", body={
        "station_id": sta["id"], "from_car_id": car1["id"],
        "to_car_id": car2["id"], "piece_ids": [p1["id"], p2["id"]]})
    c.must(200, "POST", f"/api/v1/handover-docs/{doc['id']}/pickup",
           body={}, driver=drv1["id"])
    c.must(200, "POST", f"/api/v1/handover-docs/{doc['id']}/unload",
           body={"piece_ids": [p1["id"], p2["id"]], "report_id": "DEV-RPT-1"},
           driver=drv1["id"])
    replay = c.must(200, "POST", f"/api/v1/handover-docs/{doc['id']}/unload",
                    body={"piece_ids": [p1["id"], p2["id"]], "report_id": "DEV-RPT-1"},
                    driver=drv1["id"])
    assert replay["replayed"] is True
    print("2) 卸车报告受理，设备离线补传同 report_id 命中幂等回放")

    # 责任链冲突：旧车司机已无法报到已卸下车的件
    code, err = c.call("POST", "/api/v1/deliveries",
                       body={"piece_ids": [p1["id"]], "report_id": "DEV-RPT-X"},
                       driver=drv1["id"])
    assert code == 409 and err["error"]["code"] == "PIECE_NOT_ON_DRIVER_CAR"
    print("3) 已卸未装件被旧车报到 -> 409 责任链冲突:", err["error"]["code"])

    # 新车装车，只装 p1，随后部分取消
    c.must(200, "POST", f"/api/v1/handover-docs/{doc['id']}/load",
           body={"piece_ids": [p1["id"]], "report_id": "DEV-RPT-2"},
           driver=drv2["id"])
    c.must(200, "POST", f"/api/v1/handover-docs/{doc['id']}/cancel",
           body={"reason": "新车容量不足，部分换装"})
    pending = c.must(200, "GET", f"/api/v1/stations/{sta['id']}/pending")
    assert [p["id"] for p in pending["pieces"]] == [p2["id"]]
    print("4) 部分取消：p1 随新车，p2 留站端待装（不回写旧车）")

    # 三类查询
    wb_status = c.must(200, "GET", f"/api/v1/waybills/{wb['id']}/status")
    deliverable = c.must(200, "GET", f"/api/v1/drivers/{drv2['id']}/deliverable")
    assert set(wb_status["outstanding_piece_ids"]) == {p1["id"], p2["id"]}
    assert [p["id"] for p in deliverable["pieces"]] == [p1["id"]]
    print("5) 查询：运单欠件 =", wb_status["outstanding_piece_ids"],
          "；新车司机可交付 =", [p["id"] for p in deliverable["pieces"]])

    # 终态保护
    c.must(200, "POST", "/api/v1/deliveries",
           body={"piece_ids": [p1["id"]], "report_id": "DEV-RPT-3"},
           driver=drv2["id"])
    code, err = c.call("POST", "/api/v1/handover-docs", body={
        "station_id": sta["id"], "from_car_id": car2["id"],
        "to_car_id": car1["id"], "piece_ids": [p1["id"]]})
    assert code == 409 and err["error"]["code"] == "PIECE_ALREADY_DELIVERED"
    print("6) p1 最终交付后，任何换挂冲销 -> 409:", err["error"]["code"])

    receipts = c.must(200, "GET", "/api/v1/receipts")
    print("7) 模拟回执共", len(receipts["receipts"]), "条，均为本地模拟受理")
    server.shutdown()
    server.server_close()
    print("\n冒烟测试全部通过 ✔")


if __name__ == "__main__":
    main()
