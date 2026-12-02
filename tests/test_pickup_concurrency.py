"""目的站提货并发与重启恢复测试。

* 并发备货/交出/撤权以服务接受次序为准，同一把锁串行化，绝不多交；
* 重启后授权链、备货单、确认、凭证与幂等记录完整恢复，可继续办理。
"""

from __future__ import annotations

import os
import tempfile
import threading
import unittest

from handover.errors import ConflictError, HandoverError
from handover.models import Custody
from handover.persistence import JsonFileStore
from handover.service import HandoverService


class FakeClock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        self.t += 1.0
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class ConcurrencyTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.svc = HandoverService(clock=self.clock)
        self.sta = self.svc.register_station("STA")
        self.stb = self.svc.register_station("STB")
        self.car = self.svc.register_car("C1")
        self.drv = self.svc.register_driver("d", self.car.id)
        self.fwd = self.svc.register_forwarder("F1")
        self.alice = self.svc.register_consignee("A")
        self.bob = self.svc.register_consignee("B")
        self.staff = self.svc.register_station_staff("S1", self.stb.id)
        self.wb = self.svc.register_waybill(
            "WB", self.sta.id, self.stb.id, forwarder_id=self.fwd.id)

    def _n_pieces(self, n):
        return [self.svc.register_piece(self.wb.id, f"S{i}", self.car.id)
                for i in range(n)]


class TestConcurrency(ConcurrencyTestBase):
    def test_parallel_prep_orders_same_piece_only_one_wins(self):
        pieces = self._n_pieces(20)
        self.svc.enable_pickup(
            self.fwd.id, self.wb.id,
            {p.id: self.alice.id for p in pieces}, "EN-1")
        self.svc.report_delivered(self.drv.id, [p.id for p in pieces], "RPT-1")
        errors: list[str] = []
        barrier = threading.Barrier(len(pieces) * 2)

        def build(piece, idx):
            barrier.wait()
            try:
                self.svc.create_prep_order(
                    self.staff.id, self.alice.id, [piece.id], f"OP-{idx}")
            except HandoverError as exc:
                errors.append(exc.code)

        # 每件两个线程同时建单：恰好一个成功
        threads = []
        idx = 0
        for piece in pieces:
            for _ in range(2):
                idx += 1
                t = threading.Thread(target=build, args=(piece, idx))
                threads.append(t)
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 每件恰有一个 PIECE_ALREADY_PREPPED 失败
        self.assertEqual(len(errors), len(pieces))
        self.assertTrue(all(c == "PIECE_ALREADY_PREPPED" for c in errors))
        self.assertEqual(len(self.svc.pickup.prep_orders), len(pieces))
        # 没有件被两张单同时占用
        occupied = [p.active_prep_id for p in pieces]
        self.assertEqual(len(occupied), len(set(occupied)))

    def test_parallel_handover_same_confirmation_never_double_hands(self):
        pieces = self._n_pieces(10)
        self.svc.enable_pickup(
            self.fwd.id, self.wb.id,
            {p.id: self.alice.id for p in pieces}, "EN-1")
        self.svc.report_delivered(self.drv.id, [p.id for p in pieces], "RPT-1")
        po = self.svc.create_prep_order(
            self.staff.id, self.alice.id,
            [p.id for p in pieces], "PO-1")
        oid = po["order"]["id"]
        cnf = self.svc.confirm_pickup(
            self.alice.id, oid, [p.id for p in pieces], "CF-1")
        cnf_id = cnf["confirmation"]["id"]
        results: list[tuple[bool, str]] = []
        barrier = threading.Barrier(8)

        def handover(i):
            barrier.wait()
            try:
                self.svc.handover_pickup(
                    self.staff.id, oid, cnf_id, f"HV-{i}")
                results.append((True, f"HV-{i}"))
            except HandoverError as exc:
                results.append((False, exc.code))

        threads = [threading.Thread(target=handover, args=(i,))
                   for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        successes = [r for r in results if r[0]]
        # 同一确认只能成功交出一次（后续因行已终态被拒）
        self.assertEqual(len(successes), 1)
        self.assertTrue(all(p.custody is Custody.PICKED_UP for p in pieces))
        # 每件恰好一张凭证，绝不重复
        self.assertEqual(len(self.svc.pickup.vouchers), len(pieces))

    def test_concurrent_revoke_vs_handover_no_overhand(self):
        pieces = self._n_pieces(5)
        self.svc.enable_pickup(
            self.fwd.id, self.wb.id,
            {p.id: self.alice.id for p in pieces}, "EN-1")
        self.svc.report_delivered(self.drv.id, [p.id for p in pieces], "RPT-1")
        deadline = self.clock.t + 10000
        dg = self.svc.delegate_pickup(
            self.alice.id, [p.id for p in pieces], self.bob.id,
            deadline, "DG-1")
        auth_id = dg["grants"][0]["auth_id"]
        po = self.svc.create_prep_order(
            self.staff.id, self.bob.id,
            [p.id for p in pieces], "PO-1")
        oid = po["order"]["id"]
        self.svc.confirm_pickup(
            self.bob.id, oid, [p.id for p in pieces], "CF-1")
        order_view = self.svc.get_prep_order(oid)
        cnf_id = next(l["confirmation_id"] for l in order_view["lines"])
        barrier = threading.Barrier(2)
        outcome = {}

        def revoke():
            barrier.wait()
            try:
                self.svc.revoke_grant(self.alice.id, auth_id, "RV-1")
                outcome["revoke"] = "ok"
            except HandoverError as exc:
                outcome["revoke"] = exc.code

        def handover():
            barrier.wait()
            try:
                self.svc.handover_pickup(
                    self.staff.id, oid, cnf_id, "HV-1")
                outcome["handover"] = "ok"
            except HandoverError as exc:
                outcome["handover"] = exc.code

        t1 = threading.Thread(target=revoke)
        t2 = threading.Thread(target=handover)
        t1.start(); t2.start(); t1.join(); t2.join()
        # 二者只有一个能成立：要么先交出（全部 PICKED_UP），要么先撤回（全部待退库）
        handed = sum(1 for p in pieces if p.custody is Custody.PICKED_UP)
        view = self.svc.get_prep_order(oid)
        lapsed = sum(1 for l in view["lines"]
                     if l["status"] == "PENDING_RETURN")
        self.assertEqual(handed + lapsed, len(pieces))
        if outcome["handover"] == "ok":
            self.assertEqual(handed, len(pieces))
        else:
            self.assertEqual(outcome["handover"], "PICKUP_RIGHT_LAPSED")
            self.assertEqual(lapsed, len(pieces))


class TestPickupRestart(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "state.json")

    def _new_service(self):
        # 模拟进程重启：同一快照文件、同一时钟构造全新服务实例
        return HandoverService(clock=self.clock,
                               store=JsonFileStore(self.path))

    def _bootstrap(self, svc):
        """在持久化服务上登记一套主数据并返回关键实体。"""
        sta = svc.register_station("STA")
        stb = svc.register_station("STB")
        car = svc.register_car("C1")
        drv = svc.register_driver("d", car.id)
        fwd = svc.register_forwarder("F1")
        alice = svc.register_consignee("A")
        bob = svc.register_consignee("B")
        staff = svc.register_station_staff("S1", stb.id)
        wb = svc.register_waybill(
            "WB", sta.id, stb.id, forwarder_id=fwd.id)
        return dict(sta=sta, stb=stb, car=car, drv=drv, fwd=fwd,
                    alice=alice, bob=bob, staff=staff, wb=wb)

    def test_full_state_survives_restart(self):
        svc = self._new_service()
        ctx = self._bootstrap(svc)
        wb, fwd = ctx["wb"], ctx["fwd"]
        alice, bob, staff, drv = ctx["alice"], ctx["bob"], ctx["staff"], ctx["drv"]
        pieces = [svc.register_piece(wb.id, f"S{i}", ctx["car"].id)
                  for i in range(3)]
        svc.enable_pickup(
            fwd.id, wb.id,
            {p.id: alice.id for p in pieces}, "EN-1")
        svc.delegate_pickup(
            alice.id, [pieces[0].id], bob.id,
            self.clock.t + 5000, "DG-1")
        svc.report_delivered(drv.id, [p.id for p in pieces], "RPT-1")
        po = svc.create_prep_order(
            staff.id, bob.id, [pieces[0].id], "PO-1")
        svc.confirm_pickup(
            bob.id, po["order"]["id"], [pieces[0].id], "CF-1")

        svc2 = self._new_service()
        # 授权链恢复
        self.assertEqual(svc2.pickup.current_holder(pieces[0].id), bob.id)
        self.assertEqual(svc2.pickup.current_holder(pieces[1].id), alice.id)
        # 待领库存与备货进度恢复
        inv = svc2.station_pickup_inventory(ctx["stb"].id)
        self.assertEqual(inv["awaiting_count"], 3)
        # 可继续交出
        view = svc2.get_prep_order(po["order"]["id"])
        cnf_id = view["lines"][0]["confirmation_id"]
        hv = svc2.handover_pickup(
            staff.id, po["order"]["id"], cnf_id, "HV-1")
        self.assertEqual(len(hv["vouchers"]), 1)
        self.assertIs(svc2.pieces[pieces[0].id].custody, Custody.PICKED_UP)

        # 再次重启：终态、凭证与幂等记录保持
        svc3 = self._new_service()
        self.assertIs(svc3.pieces[pieces[0].id].custody, Custody.PICKED_UP)
        # 同一身份+操作编号重送交出：回放，不产生第二张凭证
        replay = svc3.handover_pickup(
            staff.id, po["order"]["id"], cnf_id, "HV-1")
        self.assertTrue(replay.get("replayed"))
        self.assertEqual(len(svc3.pickup.vouchers), 1)
        # 编号改内容 → 冲突
        with self.assertRaises(ConflictError) as cm:
            svc3.handover_pickup(
                staff.id, po["order"]["id"], "cnf_other", "HV-1")
        self.assertEqual(cm.exception.code, "PICKUP_OP_CONFLICT")

    def test_pending_return_survives_and_must_physically_return(self):
        svc = self._new_service()
        ctx = self._bootstrap(svc)
        wb, fwd = ctx["wb"], ctx["fwd"]
        alice, bob, staff, drv = ctx["alice"], ctx["bob"], ctx["staff"], ctx["drv"]
        p = svc.register_piece(wb.id, "S1", ctx["car"].id)
        svc.enable_pickup(fwd.id, wb.id, {p.id: alice.id}, "EN-1")
        svc.report_delivered(drv.id, [p.id], "RPT-1")
        dg = svc.delegate_pickup(
            alice.id, [p.id], bob.id, self.clock.t + 5000, "DG-1")
        po = svc.create_prep_order(staff.id, bob.id, [p.id], "PO-1")
        svc.confirm_pickup(bob.id, po["order"]["id"], [p.id], "CF-1")
        svc.revoke_grant(alice.id, dg["grants"][0]["auth_id"], "RV-1")

        svc2 = self._new_service()
        view = svc2.get_prep_order(po["order"]["id"])
        self.assertEqual(view["lines"][0]["status"], "PENDING_RETURN")
        # 重启后仍不能直接再备货（必须先实际退回）
        with self.assertRaises(ConflictError) as cm:
            svc2.create_prep_order(staff.id, alice.id, [p.id], "PO-2")
        self.assertEqual(cm.exception.code, "PIECE_ALREADY_PREPPED")
        svc2.return_prep_pieces(
            staff.id, po["order"]["id"], [p.id], "RT-1")
        # 退回后权利在 alice，可重新备货
        again = svc2.create_prep_order(staff.id, alice.id, [p.id], "PO-3")
        self.assertEqual(again["lines"][0]["status"], "PREPARED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
