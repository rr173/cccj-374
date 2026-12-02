"""目的站提货领域规则测试。

覆盖：启用前置条件、授权链转授/截止时刻/撤回/到期、备货单原子性与互斥、
确认-交出两阶段、失权待退库与实际退库、逐件提货凭证、幂等与身份核对。
"""

from __future__ import annotations

import unittest

from handover.errors import (
    ConflictError,
    HandoverError,
    NotFoundError,
    StateError,
    ValidationError,
)
from handover.models import Custody
from handover.service import HandoverService


class FakeClock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        self.t += 1.0
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class PickupTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.svc = HandoverService(clock=self.clock)
        self.sta = self.svc.register_station("STA")
        self.stb = self.svc.register_station("STB")   # 目的站
        self.car = self.svc.register_car("C1")
        self.drv = self.svc.register_driver("赵司机", self.car.id)
        self.fwd = self.svc.register_forwarder("FWD-1", "货代甲")
        self.other_fwd = self.svc.register_forwarder("FWD-2", "货代乙")
        self.alice = self.svc.register_consignee("CSE-A", "张三")
        self.bob = self.svc.register_consignee("CSE-B", "李四")
        self.carol = self.svc.register_consignee("CSE-C", "王五")
        self.staff = self.svc.register_station_staff("STF-1", self.stb.id, "站员钱")
        self.other_staff = self.svc.register_station_staff(
            "STF-2", self.sta.id, "站员孙")
        self.wb = self.svc.register_waybill(
            "WB-1", self.sta.id, self.stb.id, forwarder_id=self.fwd.id)
        self.p1 = self.svc.register_piece(self.wb.id, "SEAL-1", self.car.id)
        self.p2 = self.svc.register_piece(self.wb.id, "SEAL-2", self.car.id)
        self.p3 = self.svc.register_piece(self.wb.id, "SEAL-3", self.car.id)

    def enable(self, assignments=None, op_no="EN-1", waybill=None,
               forwarder=None):
        waybill = waybill or self.wb
        forwarder = forwarder or self.fwd
        assignments = assignments or {
            self.p1.id: self.alice.id,
            self.p2.id: self.alice.id,
            self.p3.id: self.alice.id,
        }
        return self.svc.enable_pickup(
            forwarder.id, waybill.id, assignments, op_no)

    def deliver(self, pieces=None, report_id="RPT-D1"):
        pieces = pieces or [self.p1, self.p2, self.p3]
        return self.svc.report_delivered(
            self.drv.id, [p.id for p in pieces], report_id)

    def deadline_in(self, seconds: float) -> float:
        return self.clock.t + seconds


class TestEnablement(PickupTestBase):
    def test_enable_before_delivery_and_initial_consignees(self):
        r = self.enable()
        self.assertEqual(len(r["grants"]), 3)
        self.assertTrue(self.wb.pickup_enabled)
        for pid in (self.p1.id, self.p2.id, self.p3.id):
            self.assertEqual(self.svc.pickup.current_holder(pid), self.alice.id)
        # 不同货件可登记不同初始收货人
        wb2 = self.svc.register_waybill(
            "WB-2", self.sta.id, self.stb.id, forwarder_id=self.fwd.id)
        q1 = self.svc.register_piece(wb2.id, "X1", self.car.id)
        q2 = self.svc.register_piece(wb2.id, "X2", self.car.id)
        self.svc.enable_pickup(self.fwd.id, wb2.id,
                               {q1.id: self.alice.id, q2.id: self.bob.id},
                               "EN-2")
        self.assertEqual(self.svc.pickup.current_holder(q1.id), self.alice.id)
        self.assertEqual(self.svc.pickup.current_holder(q2.id), self.bob.id)

    def test_enable_requires_all_pieces_assigned(self):
        with self.assertRaises(ValidationError) as cm:
            self.svc.enable_pickup(
                self.fwd.id, self.wb.id, {self.p1.id: self.alice.id}, "EN-X")
        self.assertEqual(cm.exception.code, "INITIAL_CONSIGNEE_MISMATCH")

    def test_forwarder_waybill_correspondence_checked(self):
        with self.assertRaises(ConflictError) as cm:
            self.enable(forwarder=self.other_fwd)
        self.assertEqual(cm.exception.code, "FORWARDER_WAYBILL_MISMATCH")

    def test_cannot_enable_after_first_carrier_delivery(self):
        self.svc.report_delivered(self.drv.id, [self.p1.id], "RPT-EARLY")
        with self.assertRaises(StateError) as cm:
            self.enable()
        self.assertEqual(cm.exception.code, "PICKUP_ENABLE_TOO_LATE")

    def test_cannot_enable_twice_or_add_pieces_after(self):
        self.enable()
        with self.assertRaises(StateError) as cm:
            self.enable(op_no="EN-2")
        self.assertEqual(cm.exception.code, "PICKUP_ALREADY_ENABLED")
        with self.assertRaises(StateError) as cm2:
            self.svc.register_piece(self.wb.id, "SEAL-NEW", self.car.id)
        self.assertEqual(cm2.exception.code, "PICKUP_ALREADY_ENABLED")

    def test_non_enabled_waybill_keeps_original_flow(self):
        wb_old = self.svc.register_waybill(
            "WB-OLD", self.sta.id, self.stb.id)
        p = self.svc.register_piece(wb_old.id, "OLD-1", self.car.id)
        self.svc.report_delivered(self.drv.id, [p.id], "RPT-OLD")
        self.assertIs(p.custody, Custody.DELIVERED)

    def test_delivery_confirm_and_payable_still_apply(self):
        carrier = self.svc.register_carrier("CARR-1")
        self.svc.assign_car_carrier(self.car.id, carrier.id)
        self.svc.register_freight(self.p1.id, 5000)
        self.enable()
        r = self.deliver(pieces=[self.p1])
        self.assertEqual(r["results"][0]["status"], "AWAITING_PICKUP")
        self.assertIs(self.p1.custody, Custody.AWAITING_PICKUP)
        self.assertEqual(self.p1.station_id, self.stb.id)
        # 应付照常产生、不重复计费
        self.assertEqual(self.svc.piece_payable(self.p1.id)["unpaid"], 5000)
        replay = self.svc.report_delivered(self.drv.id, [self.p1.id], "RPT-D1")
        self.assertTrue(replay.get("replayed"))
        self.assertEqual(self.svc.piece_payable(self.p1.id)["unpaid"], 5000)


class TestDelegation(PickupTestBase):
    def test_delegation_chain_and_single_holder(self):
        self.enable()
        self.deliver()
        d1 = self.svc.delegate_pickup(
            self.alice.id, [self.p1.id], self.bob.id,
            self.deadline_in(1000), "DG-1")
        self.assertEqual(d1["grants"][0]["kind"], "DELEGATION")
        self.assertEqual(self.svc.pickup.current_holder(self.p1.id), self.bob.id)
        self.assertEqual(self.svc.pickup.current_holder(self.p2.id), self.alice.id)
        # 再转授
        self.svc.delegate_pickup(
            self.bob.id, [self.p1.id], self.carol.id,
            self.deadline_in(500), "DG-2")
        self.assertEqual(self.svc.pickup.current_holder(self.p1.id),
                         self.carol.id)

    def test_only_current_holder_may_delegate(self):
        self.enable()
        self.deliver()
        # bob 对 p1 没有权利
        with self.assertRaises(ConflictError) as cm:
            self.svc.delegate_pickup(
                self.bob.id, [self.p1.id], self.carol.id,
                self.deadline_in(100), "DG-X")
        self.assertEqual(cm.exception.code, "NOT_RIGHT_HOLDER")

    def test_deadline_cannot_exceed_grant_cap_per_piece(self):
        self.enable()
        self.deliver()
        cap = self.deadline_in(1000)
        self.svc.delegate_pickup(
            self.alice.id, [self.p1.id], self.bob.id, cap, "DG-1")
        with self.assertRaises(StateError) as cm:
            self.svc.delegate_pickup(
                self.bob.id, [self.p1.id], self.carol.id, cap + 1, "DG-2")
        self.assertEqual(cm.exception.code, "DEADLINE_EXCEEDS_GRANT")

    def test_deadline_must_be_future(self):
        self.enable()
        self.deliver()
        with self.assertRaises(StateError) as cm:
            self.svc.delegate_pickup(
                self.alice.id, [self.p1.id], self.bob.id,
                self.clock.t - 1, "DG-X")
        self.assertEqual(cm.exception.code, "DEADLINE_IN_PAST")

    def test_cannot_delegate_handed_piece_or_to_self(self):
        self.enable()
        self.deliver()
        with self.assertRaises(ValidationError):
            self.svc.delegate_pickup(
                self.alice.id, [self.p1.id], self.alice.id,
                self.deadline_in(100), "DG-SELF")
        # 交出后再转授
        po = self.svc.create_prep_order(
            self.staff.id, self.alice.id, [self.p1.id], "PO-1")
        cnf = self.svc.confirm_pickup(
            self.alice.id, po["order"]["id"], [self.p1.id], "CF-1")
        self.svc.handover_pickup(
            self.staff.id, po["order"]["id"],
            cnf["confirmation"]["id"], "HV-1")
        with self.assertRaises(ConflictError) as cm:
            self.svc.delegate_pickup(
                self.alice.id, [self.p1.id], self.bob.id,
                self.deadline_in(100), "DG-AFTER")
        self.assertEqual(cm.exception.code, "PIECE_ALREADY_PICKED_UP")

    def test_rights_can_be_assigned_before_carrier_delivery(self):
        # 实际尚未完成承运交付的件可以分配提货权，但不能备货/交出
        self.enable()
        self.svc.delegate_pickup(
            self.alice.id, [self.p1.id], self.bob.id,
            self.deadline_in(1000), "DG-EARLY")
        self.assertEqual(self.svc.pickup.current_holder(self.p1.id), self.bob.id)
        with self.assertRaises(ConflictError) as cm:
            self.svc.create_prep_order(
                self.staff.id, self.bob.id, [self.p1.id], "PO-EARLY")
        self.assertEqual(cm.exception.code, "PIECE_NOT_PICKABLE")


class TestRevocationAndExpiry(PickupTestBase):
    def test_revoke_restores_right_to_nearest_valid_ancestor(self):
        self.enable()
        self.deliver()
        cap = self.deadline_in(1000)
        g1 = self.svc.delegate_pickup(
            self.alice.id, [self.p1.id], self.bob.id, cap, "DG-1")
        self.svc.delegate_pickup(
            self.bob.id, [self.p1.id], self.carol.id,
            self.deadline_in(500), "DG-2")
        auth_ab = g1["grants"][0]["auth_id"]
        r = self.svc.revoke_grant(self.alice.id, auth_ab, "RV-1")
        self.assertEqual(r["affected_piece_ids"], [self.p1.id])
        # 下游全部失效，权利回到 alice
        self.assertEqual(self.svc.pickup.current_holder(self.p1.id),
                         self.alice.id)

    def test_revoke_only_own_authorization(self):
        self.enable()
        self.deliver()
        g1 = self.svc.delegate_pickup(
            self.alice.id, [self.p1.id], self.bob.id,
            self.deadline_in(1000), "DG-1")
        # carol 不是该授权的发出人
        with self.assertRaises(ConflictError) as cm:
            self.svc.revoke_grant(self.carol.id,
                                  g1["grants"][0]["auth_id"], "RV-X")
        self.assertEqual(cm.exception.code, "GRANT_OWNER_MISMATCH")

    def test_root_grant_not_revocable_and_unknown_auth_404(self):
        self.enable()
        root = self.svc.pickup._effective_grant(self.p1.id)
        with self.assertRaises(StateError) as cm:
            self.svc.revoke_grant(self.alice.id, root.auth_id, "RV-ROOT")
        self.assertEqual(cm.exception.code, "ROOT_GRANT_NOT_REVOCABLE")
        with self.assertRaises(NotFoundError):
            self.svc.revoke_grant(self.alice.id, "auth_nope", "RV-404")

    def test_expiry_uses_server_clock_and_reverts_to_ancestor(self):
        self.enable()
        self.deliver()
        deadline = self.deadline_in(100)
        self.svc.delegate_pickup(
            self.alice.id, [self.p1.id], self.bob.id, deadline, "DG-1")
        self.assertEqual(self.svc.pickup.current_holder(self.p1.id), self.bob.id)
        self.clock.advance(101)
        # 下一次写操作触发到期物化
        self.svc.delegate_pickup(
            self.alice.id, [self.p2.id], self.bob.id,
            self.deadline_in(100), "DG-2")
        self.assertEqual(self.svc.pickup.current_holder(self.p1.id),
                         self.alice.id)
        grant = self.svc.pickup._effective_grant(self.p1.id)
        self.assertIsNotNone(grant)
        # 已失效的 bob 授权状态留痕
        expired = [g for g in self.svc.pickup.grants.values()
                   if g.piece_id == self.p1.id
                   and g.grantee_id == self.bob.id][0]
        self.assertEqual(expired.status.value, "EXPIRED")

    def test_revoke_does_not_affect_handed_pieces(self):
        self.enable()
        self.deliver()
        g1 = self.svc.delegate_pickup(
            self.alice.id, [self.p1.id, self.p2.id], self.bob.id,
            self.deadline_in(1000), "DG-1")
        po = self.svc.create_prep_order(
            self.staff.id, self.bob.id, [self.p1.id, self.p2.id], "PO-1")
        # 先交出 p1
        cnf = self.svc.confirm_pickup(
            self.bob.id, po["order"]["id"], [self.p1.id], "CF-1")
        self.svc.handover_pickup(
            self.staff.id, po["order"]["id"],
            cnf["confirmation"]["id"], "HV-1")
        # 撤回整笔授权
        self.svc.revoke_grant(self.alice.id,
                              g1["grants"][0]["auth_id"], "RV-1")
        # 已签收的 p1 终态不变
        self.assertIs(self.p1.custody, Custody.PICKED_UP)
        # p2 权利回到 alice，备货行待退库
        self.assertEqual(self.svc.pickup.current_holder(self.p2.id),
                         self.alice.id)
        view = self.svc.get_prep_order(po["order"]["id"])
        statuses = {l["piece_id"]: l["status"] for l in view["lines"]}
        self.assertEqual(statuses[self.p1.id], "HANDED")
        self.assertEqual(statuses[self.p2.id], "PENDING_RETURN")


class TestPrepOrder(PickupTestBase):
    def _prep(self, consignee=None, pieces=None, op_no="PO-1", staff=None):
        consignee = consignee or self.alice
        pieces = pieces or [self.p1, self.p2]
        return self.svc.create_prep_order(
            (staff or self.staff).id, consignee.id,
            [p.id for p in pieces], op_no)

    def test_create_order_atomic_and_exclusive(self):
        self.enable()
        self.deliver()
        r = self._prep()
        self.assertEqual(len(r["lines"]), 2)
        self.assertEqual(r["lines"][0]["status"], "PREPARED")
        # 同件不能进两张未处理完的单
        with self.assertRaises(ConflictError) as cm:
            self.svc.create_prep_order(
                self.staff.id, self.alice.id, [self.p1.id], "PO-2")
        self.assertEqual(cm.exception.code, "PIECE_ALREADY_PREPPED")

    def test_create_rejects_whole_order_if_any_piece_invalid(self):
        self.enable()
        self.deliver()
        # p3 不交给 alice（改授给 bob），整单必须拒绝且不留部分状态
        self.svc.delegate_pickup(
            self.alice.id, [self.p3.id], self.bob.id,
            self.deadline_in(1000), "DG-1")
        with self.assertRaises(ConflictError) as cm:
            self.svc.create_prep_order(
                self.staff.id, self.alice.id,
                [self.p1.id, self.p2.id, self.p3.id], "PO-BAD")
        self.assertEqual(cm.exception.code, "NOT_RIGHT_HOLDER")
        self.assertEqual(self.p1.active_prep_id, None)
        self.assertEqual(self.p2.active_prep_id, None)
        self.assertEqual(self.p3.active_prep_id, None)

    def test_staff_station_correspondence_checked(self):
        self.enable()
        self.deliver()
        with self.assertRaises(ConflictError) as cm:
            self._prep(staff=self.other_staff)
        self.assertEqual(cm.exception.code, "PIECE_NOT_PICKABLE")

    def test_confirm_then_handover_two_phase_and_voucher(self):
        self.enable()
        self.deliver()
        po = self._prep(pieces=[self.p1, self.p2])
        oid = po["order"]["id"]
        # 站员不能替提货人确认（身份不符）
        with self.assertRaises(ConflictError) as cm:
            self.svc.confirm_pickup(self.bob.id, oid, [self.p1.id], "CF-X")
        self.assertEqual(cm.exception.code, "CONSIGNEE_ORDER_MISMATCH")
        # 分批：先确认 p1
        cnf = self.svc.confirm_pickup(self.alice.id, oid, [self.p1.id], "CF-1")
        hv = self.svc.handover_pickup(
            self.staff.id, oid, cnf["confirmation"]["id"], "HV-1")
        self.assertEqual(hv["handed_piece_ids"], [self.p1.id])
        voucher = hv["vouchers"][0]
        self.assertEqual(voucher["station_id"], self.stb.id)
        self.assertEqual(voucher["consignee_id"], self.alice.id)
        self.assertEqual(voucher["piece_id"], self.p1.id)
        self.assertEqual(voucher["delivery_receipt_no"],
                         self.p1.delivery_receipt_no)
        self.assertTrue(voucher["grant_chain"])  # 关联授权来源
        self.assertIs(self.p1.custody, Custody.PICKED_UP)
        # p2 仍可另行确认签收
        cnf2 = self.svc.confirm_pickup(self.alice.id, oid, [self.p2.id], "CF-2")
        self.svc.handover_pickup(
            self.staff.id, oid, cnf2["confirmation"]["id"], "HV-2")
        self.assertIs(self.p2.custody, Custody.PICKED_UP)
        view = self.svc.get_prep_order(oid)
        self.assertEqual(view["status"], "COMPLETED")
        self.assertTrue(all(l["status"] == "HANDED" for l in view["lines"]))

    def test_handover_requires_matching_order_and_confirmation_list(self):
        self.enable()
        self.deliver()
        po = self._prep()
        oid = po["order"]["id"]
        cnf = self.svc.confirm_pickup(
            self.alice.id, oid, [self.p1.id, self.p2.id], "CF-1")
        # 别的备货单不能用这张确认
        other = self.svc.create_prep_order(
            self.staff.id, self.bob.id, [], "PO-EMPTY") if False else None
        with self.assertRaises(NotFoundError):
            self.svc.handover_pickup(
                self.staff.id, "po_nonexistent",
                cnf["confirmation"]["id"], "HV-X")
        # 未确认的件不能交出（构造一张只含 p3 的单）
        po3 = self.svc.create_prep_order(
            self.staff.id, self.alice.id, [self.p3.id], "PO-3")
        with self.assertRaises(ValidationError) as cm:
            self.svc.handover_pickup(
                self.staff.id, po3["order"]["id"],
                cnf["confirmation"]["id"], "HV-X2")
        self.assertEqual(cm.exception.code, "CONFIRMATION_ORDER_MISMATCH")

    def test_lapsed_line_blocks_handover_and_needs_physical_return(self):
        self.enable()
        self.deliver()
        g1 = self.svc.delegate_pickup(
            self.alice.id, [self.p1.id], self.bob.id,
            self.deadline_in(1000), "DG-1")
        po = self.svc.create_prep_order(
            self.staff.id, self.bob.id, [self.p1.id], "PO-1")
        oid = po["order"]["id"]
        self.svc.confirm_pickup(self.bob.id, oid, [self.p1.id], "CF-1")
        # 备货后撤回：立即失权待退库，原确认作废
        self.svc.revoke_grant(self.alice.id,
                              g1["grants"][0]["auth_id"], "RV-1")
        view = self.svc.get_prep_order(oid)
        self.assertEqual(view["lines"][0]["status"], "PENDING_RETURN")
        self.assertIsNone(view["lines"][0]["confirmation_id"])
        # 重新获得权利也不能恢复旧单资格
        self.svc.delegate_pickup(
            self.alice.id, [self.p1.id], self.bob.id,
            self.deadline_in(1000), "DG-2")
        view2 = self.svc.get_prep_order(oid)
        self.assertEqual(view2["lines"][0]["status"], "PENDING_RETURN")
        # 必须实际退回
        self.svc.return_prep_pieces(
            self.staff.id, oid, [self.p1.id], "RT-1", reason="失权退库")
        self.assertIsNone(self.p1.active_prep_id)
        # 退回后可再次备货并交出
        po2 = self.svc.create_prep_order(
            self.staff.id, self.bob.id, [self.p1.id], "PO-2")
        cnf2 = self.svc.confirm_pickup(
            self.bob.id, po2["order"]["id"], [self.p1.id], "CF-2")
        hv = self.svc.handover_pickup(
            self.staff.id, po2["order"]["id"],
            cnf2["confirmation"]["id"], "HV-2")
        self.assertEqual(hv["vouchers"][0]["piece_id"], self.p1.id)

    def test_right_change_between_confirm_and_handover_rejects_batch(self):
        self.enable()
        self.deliver()
        g1 = self.svc.delegate_pickup(
            self.alice.id, [self.p1.id, self.p2.id], self.bob.id,
            self.deadline_in(1000), "DG-1")
        po = self.svc.create_prep_order(
            self.staff.id, self.bob.id, [self.p1.id, self.p2.id], "PO-1")
        oid = po["order"]["id"]
        cnf = self.svc.confirm_pickup(
            self.bob.id, oid, [self.p1.id, self.p2.id], "CF-1")
        # 确认后、交出前转走 p1
        self.svc.delegate_pickup(
            self.bob.id, [self.p1.id], self.carol.id,
            self.deadline_in(500), "DG-2")
        with self.assertRaises(ConflictError) as cm:
            self.svc.handover_pickup(
                self.staff.id, oid, cnf["confirmation"]["id"], "HV-X")
        self.assertEqual(cm.exception.code, "PICKUP_RIGHT_LAPSED")
        # 整批未交出：p2 权利未变仍是 CONFIRMED，p1 待退库
        view = self.svc.get_prep_order(oid)
        statuses = {l["piece_id"]: l["status"] for l in view["lines"]}
        self.assertEqual(statuses[self.p1.id], "PENDING_RETURN")
        self.assertEqual(statuses[self.p2.id], "CONFIRMED")
        # 同单权利未变的 p2 仍可签收
        cnf2 = self.svc.confirm_pickup(self.bob.id, oid, [self.p2.id], "CF-2")
        self.svc.handover_pickup(
            self.staff.id, oid, cnf2["confirmation"]["id"], "HV-2")
        self.assertIs(self.p2.custody, Custody.PICKED_UP)

    def test_return_unchanged_right_line_and_complete_order(self):
        self.enable()
        self.deliver()
        po = self._prep(pieces=[self.p1, self.p2])
        oid = po["order"]["id"]
        cnf = self.svc.confirm_pickup(self.alice.id, oid, [self.p1.id], "CF-1")
        # 权利未变的件也可退库；退库后原确认不能再交出
        self.svc.return_prep_pieces(
            self.staff.id, oid, [self.p1.id], "RT-1")
        with self.assertRaises(ConflictError) as cm:
            self.svc.handover_pickup(
                self.staff.id, oid, cnf["confirmation"]["id"], "HV-X")
        self.assertEqual(cm.exception.code, "CONFIRMATION_NOT_USABLE")
        # p2 交出后整单完结
        cnf2 = self.svc.confirm_pickup(self.alice.id, oid, [self.p2.id], "CF-2")
        self.svc.handover_pickup(
            self.staff.id, oid, cnf2["confirmation"]["id"], "HV-2")
        view = self.svc.get_prep_order(oid)
        self.assertEqual(view["status"], "COMPLETED")
        statuses = {l["piece_id"]: l["status"] for l in view["lines"]}
        self.assertEqual(statuses[self.p1.id], "RETURNED")
        self.assertEqual(statuses[self.p2.id], "HANDED")

    def test_duplicate_confirmation_cannot_be_reused_after_line_terminal(self):
        self.enable()
        self.deliver()
        po = self._prep(pieces=[self.p1])
        oid = po["order"]["id"]
        cnf = self.svc.confirm_pickup(self.alice.id, oid, [self.p1.id], "CF-1")
        self.svc.handover_pickup(
            self.staff.id, oid, cnf["confirmation"]["id"], "HV-1")
        # 再次交出同一确认：行已终态
        with self.assertRaises(ConflictError) as cm:
            self.svc.handover_pickup(
                self.staff.id, oid, cnf["confirmation"]["id"], "HV-2")
        self.assertEqual(cm.exception.code, "CONFIRMATION_NOT_USABLE")


class TestIdempotency(PickupTestBase):
    def test_same_identity_and_op_no_replays_original_result(self):
        self.enable()
        self.deliver()
        payload = dict(consignee_id=self.alice.id,
                       piece_ids=[self.p1.id, self.p2.id])
        r1 = self.svc.create_prep_order(
            self.staff.id, self.alice.id, [self.p1.id, self.p2.id], "OP-9")
        r2 = self.svc.create_prep_order(
            self.staff.id, self.alice.id, [self.p1.id, self.p2.id], "OP-9")
        self.assertTrue(r2.get("replayed"))
        self.assertEqual(r1["order"]["id"], r2["order"]["id"])
        # 没有产生第二张单
        self.assertEqual(len(self.svc.pickup.prep_orders), 1)

    def test_same_op_no_different_content_conflicts(self):
        self.enable()
        self.deliver()
        self.svc.create_prep_order(
            self.staff.id, self.alice.id, [self.p1.id], "OP-9")
        with self.assertRaises(ConflictError) as cm:
            self.svc.create_prep_order(
                self.staff.id, self.alice.id, [self.p2.id], "OP-9")
        self.assertEqual(cm.exception.code, "PICKUP_OP_CONFLICT")

    def test_op_no_scoped_per_identity(self):
        self.enable()
        self.deliver()
        # 不同身份可复用同一编号字符串
        self.svc.delegate_pickup(
            self.alice.id, [self.p1.id], self.bob.id,
            self.deadline_in(1000), "SHARED-NO")
        r = self.svc.create_prep_order(
            self.staff.id, self.bob.id, [self.p1.id], "SHARED-NO")
        self.assertFalse(r.get("replayed"))

    def test_failed_write_does_not_consume_op_no(self):
        self.enable()
        self.deliver()
        # 首次非法（bob 无权）
        with self.assertRaises(ConflictError):
            self.svc.create_prep_order(
                self.staff.id, self.bob.id, [self.p1.id], "OP-RETRY")
        # 编号未被占用：alice 用同一编号成功
        r = self.svc.create_prep_order(
            self.staff.id, self.alice.id, [self.p1.id], "OP-RETRY")
        self.assertFalse(r.get("replayed"))


class TestQueries(PickupTestBase):
    def test_station_inventory_states(self):
        self.enable()
        self.deliver()
        inv = self.svc.station_pickup_inventory(self.stb.id)
        self.assertEqual(inv["in_stock_count"], 3)
        self.assertEqual(inv["awaiting_count"], 3)
        po = self.svc.create_prep_order(
            self.staff.id, self.alice.id, [self.p1.id], "PO-1")
        inv2 = self.svc.station_pickup_inventory(self.stb.id)
        self.assertEqual(inv2["prepped_count"], 1)
        self.assertEqual(inv2["in_stock_count"], 2)
        states = {r["piece_id"]: r["state"] for r in inv2["pieces"]}
        self.assertEqual(states[self.p1.id], "PREPPED")
        # 失权后变待退库
        g = self.svc.pickup._effective_grant(self.p1.id)
        self.svc.delegate_pickup(
            self.alice.id, [self.p1.id], self.bob.id,
            self.deadline_in(1000), "DG-1")
        inv3 = self.svc.station_pickup_inventory(self.stb.id)
        states3 = {r["piece_id"]: r["state"] for r in inv3["pieces"]}
        self.assertEqual(states3[self.p1.id], "PENDING_RETURN")
        self.assertEqual(inv3["pending_return_count"], 1)

    def test_consignee_sees_only_own_current_pieces_orders_vouchers(self):
        self.enable()
        self.deliver()
        self.svc.delegate_pickup(
            self.alice.id, [self.p1.id], self.bob.id,
            self.deadline_in(1000), "DG-1")
        bob_view = self.svc.consignee_pickup_pieces(self.bob.id)
        self.assertEqual({p["piece_id"] for p in bob_view["pieces"]},
                         {self.p1.id})
        alice_view = self.svc.consignee_pickup_pieces(self.alice.id)
        self.assertEqual({p["piece_id"] for p in alice_view["pieces"]},
                         {self.p2.id, self.p3.id})
        # bob 备货、签收后只能查到自己的单与凭证
        po = self.svc.create_prep_order(
            self.staff.id, self.bob.id, [self.p1.id], "PO-1")
        orders = self.svc.consignee_prep_orders(self.bob.id)
        self.assertEqual(len(orders["prep_orders"]), 1)
        self.assertEqual(self.svc.consignee_prep_orders(
            self.alice.id)["count"], 0)
        cnf = self.svc.confirm_pickup(
            self.bob.id, po["order"]["id"], [self.p1.id], "CF-1")
        self.svc.handover_pickup(
            self.staff.id, po["order"]["id"],
            cnf["confirmation"]["id"], "HV-1")
        # 已交出的件不再出现在“当前有权领取”清单
        bob_after = self.svc.consignee_pickup_pieces(self.bob.id)
        self.assertEqual(bob_after["count"], 0)
        vouchers = self.svc.consignee_vouchers(self.bob.id)
        self.assertEqual(vouchers["count"], 1)
        self.assertEqual(vouchers["vouchers"][0]["piece_id"], self.p1.id)
        self.assertEqual(self.svc.consignee_vouchers(self.alice.id)["count"], 0)

    def test_piece_pickup_view_chain_and_unknown_entities(self):
        self.enable()
        self.deliver()
        self.svc.delegate_pickup(
            self.alice.id, [self.p1.id], self.bob.id,
            self.deadline_in(1000), "DG-1")
        view = self.svc.piece_pickup_view(self.p1.id)
        self.assertEqual(view["current_holder_consignee_id"], self.bob.id)
        self.assertEqual(len(view["grant_chain"]), 2)  # 根 → 转授
        with self.assertRaises(NotFoundError):
            self.svc.piece_pickup_view("pc_nope")
        with self.assertRaises(NotFoundError):
            self.svc.get_pickup_voucher("VCP-NOPE")


if __name__ == "__main__":
    unittest.main(verbosity=2)
