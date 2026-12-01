"""货运财务领域规则测试：计费、调减、结算抵扣、打款批次状态机。"""

from __future__ import annotations

import unittest

from handover.errors import ConflictError, NotFoundError, StateError, ValidationError
from handover.service import HandoverService


class FakeClock:
    def __init__(self) -> None:
        self.t = 1_000.0

    def __call__(self) -> float:
        self.t += 1.0
        return self.t


class FinanceTestBase(unittest.TestCase):
    """基础布景：两站两车两司机一运单，carrier1 登记在 car1 上。"""

    def setUp(self) -> None:
        self.svc = HandoverService(clock=FakeClock())
        self.st_a = self.svc.register_station("STA")
        self.st_b = self.svc.register_station("STB")
        self.car1 = self.svc.register_car("C001")
        self.car2 = self.svc.register_car("C002")
        self.drv1 = self.svc.register_driver("赵司机", self.car1.id)
        self.drv2 = self.svc.register_driver("钱司机", self.car2.id)
        self.wb = self.svc.register_waybill("WB-1", self.st_a.id, self.st_b.id)
        self.carrier1 = self.svc.register_carrier("CARR-1", "顺达承运")
        self.carrier2 = self.svc.register_carrier("CARR-2", "安达承运")
        self.svc.assign_car_carrier(self.car1.id, self.carrier1.id)

    # --- 工具 -------------------------------------------------------------

    def _piece(self, seal: str, freight: int | None = None,
               car=None, piece_id: str | None = None):
        car = car or self.car1
        p = self.svc.register_piece(self.wb.id, seal, car.id, piece_id=piece_id)
        if freight is not None:
            self.svc.register_freight(p.id, freight)
        return p

    def _deliver(self, driver, pieces, report_id: str):
        ids = [p.id if hasattr(p, "id") else p for p in pieces]
        return self.svc.report_delivered(driver.id, ids, report_id)

    def _settle_and_pay(self, carrier, request_no: str, outcome="success"):
        """发起结算 → 打款端定结果 → 回调入账，返回批次 dict。"""
        result = self.svc.initiate_settlement(carrier.id, request_no)
        self.assertTrue(result["created"])
        batch = result["batch"]
        if batch["status"] == "PENDING_PAYMENT":
            self.svc.mock_payment_set_outcome(batch["batch_no"], outcome)
            done = self.svc.apply_payment_result(batch["id"], outcome)
            batch = done["batch"]
        return batch


class TestPayableCreation(FinanceTestBase):
    def test_delivery_creates_payable_for_priced_piece(self):
        p = self._piece("SEAL-1", freight=12000)
        resp = self._deliver(self.drv1, [p], "RPT-D1")
        line = resp["results"][0]
        self.assertEqual(line["payable"]["carrier_id"], self.carrier1.id)
        self.assertEqual(line["payable"]["agreed_amount"], 12000)
        view = self.svc.piece_payable(p.id)
        self.assertEqual(view["agreed_amount"], 12000)
        self.assertEqual(view["adjusted_amount"], 12000)
        self.assertEqual(view["settled_amount"], 0)
        self.assertEqual(view["unpaid"], 12000)
        self.assertEqual(view["overpaid"], 0)
        self.assertEqual(view["currency"], "CNY")

    def test_unpriced_piece_creates_no_payable(self):
        p = self._piece("SEAL-1")  # 无约定运费
        resp = self._deliver(self.drv1, [p], "RPT-D1")
        self.assertNotIn("payable", resp["results"][0])
        with self.assertRaises(NotFoundError) as cm:
            self.svc.piece_payable(p.id)
        self.assertEqual(cm.exception.code, "PAYABLE_NOT_FOUND")

    def test_delivery_rejected_when_car_has_no_carrier(self):
        """有约定运费的货件，载车未登记承运方 → 拒绝该次交付。"""
        p = self._piece("SEAL-1", freight=5000, car=self.car2)  # car2 无承运方
        with self.assertRaises(StateError) as cm:
            self._deliver(self.drv2, [p], "RPT-D-BAD")
        self.assertEqual(cm.exception.code, "CAR_NO_CARRIER")
        # 交付未生效，货件仍在车上
        self.assertEqual(self.svc.pieces[p.id].custody.value, "ON_CAR")
        # 补上承运方登记后即可交付
        self.svc.assign_car_carrier(self.car2.id, self.carrier2.id)
        self._deliver(self.drv2, [p], "RPT-D-OK")
        view = self.svc.piece_payable(p.id)
        self.assertEqual(view["carrier_id"], self.carrier2.id)

    def test_duplicate_receipts_not_double_charged(self):
        """每件最多一笔应付：同 report_id 重放 / 同车新 report_id 幂等行都不重复计费。"""
        p = self._piece("SEAL-1", freight=8000)
        self._deliver(self.drv1, [p], "RPT-D1")
        replay = self._deliver(self.drv1, [p], "RPT-D1")  # 整批重放
        self.assertTrue(replay["replayed"])
        again = self._deliver(self.drv1, [p], "RPT-D1B")  # 逐件幂等行
        self.assertTrue(again["results"][0].get("idempotent"))
        self.assertEqual(len(self.svc.finance.payables), 1)
        self.assertEqual(self.svc.piece_payable(p.id)["agreed_amount"], 8000)

    def test_freight_registration_rules(self):
        p = self._piece("SEAL-1", freight=1000)
        # 交付前可调整约定运费
        self.svc.register_freight(p.id, 2000)
        self.assertEqual(self.svc.pieces[p.id].agreed_freight, 2000)
        # 非正整数 / 非整数拒绝
        for bad in (0, -5, 1.5, "1000", True):
            with self.assertRaises(ValidationError):
                self.svc.register_freight(p.id, bad)
        # 交付后不能再登记
        self._deliver(self.drv1, [p], "RPT-D1")
        with self.assertRaises(StateError) as cm:
            self.svc.register_freight(p.id, 3000)
        self.assertEqual(cm.exception.code, "PIECE_ALREADY_DELIVERED")

    def test_payable_seq_follows_delivery_order_and_piece_id(self):
        """计费序号按最终交付接受顺序；同次交付按货件 ID 排序。"""
        pc = self._piece("SEAL-C", freight=100, piece_id="pc_c")
        pa = self._piece("SEAL-A", freight=100, piece_id="pc_a")
        pb = self._piece("SEAL-B", freight=100, piece_id="pc_b")
        # 请求顺序乱序，计费序号应按 piece_id 排序分配
        self._deliver(self.drv1, [pc, pa, pb], "RPT-D1")
        seqs = {pid: self.svc.piece_payable(pid)["seq"]
                for pid in ("pc_a", "pc_b", "pc_c")}
        self.assertLess(seqs["pc_a"], seqs["pc_b"])
        self.assertLess(seqs["pc_b"], seqs["pc_c"])
        # 后一次交付的序号更靠后
        pd = self._piece("SEAL-D", freight=100, piece_id="pc_b2")
        self._deliver(self.drv1, [pd], "RPT-D2")
        self.assertLess(seqs["pc_c"], self.svc.piece_payable(pd.id)["seq"])


class TestDisputeReduction(FinanceTestBase):
    def setUp(self):
        super().setUp()
        self.p = self._piece("SEAL-1", freight=10000)
        self._deliver(self.drv1, [self.p], "RPT-D1")

    def test_reduction_basic(self):
        r = self.svc.reduce_freight(self.p.id, "DSP-1", 3000)
        self.assertEqual(r["payable"]["adjusted_amount"], 7000)
        self.assertEqual(r["payable"]["reduced_total"], 3000)
        self.assertEqual(r["payable"]["unpaid"], 7000)
        # 可多次调减
        self.svc.reduce_freight(self.p.id, "DSP-2", 2000)
        view = self.svc.piece_payable(self.p.id)
        self.assertEqual(view["adjusted_amount"], 5000)
        self.assertEqual(len(view["reductions"]), 2)

    def test_reduction_idempotent_and_conflict(self):
        first = self.svc.reduce_freight(self.p.id, "DSP-1", 3000)
        again = self.svc.reduce_freight(self.p.id, "DSP-1", 3000)
        self.assertTrue(again["replayed"])
        self.assertEqual(first["payable"], again["payable"])
        # 同编号改内容 → 409
        with self.assertRaises(ConflictError) as cm:
            self.svc.reduce_freight(self.p.id, "DSP-1", 4000)
        self.assertEqual(cm.exception.code, "DISPUTE_CONFLICT")
        other = self._piece("SEAL-2", freight=1000)
        self._deliver(self.drv1, [other], "RPT-D2")
        with self.assertRaises(ConflictError):
            self.svc.reduce_freight(other.id, "DSP-1", 3000)

    def test_reduction_cumulative_cap(self):
        self.svc.reduce_freight(self.p.id, "DSP-1", 7000)
        with self.assertRaises(StateError) as cm:
            self.svc.reduce_freight(self.p.id, "DSP-2", 3001)
        self.assertEqual(cm.exception.code, "REDUCTION_EXCEEDS_AGREED")
        # 调减到 0 是允许的
        self.svc.reduce_freight(self.p.id, "DSP-2", 3000)
        self.assertEqual(self.svc.piece_payable(self.p.id)["adjusted_amount"], 0)

    def test_reduction_requires_delivered_payable(self):
        undelivered = self._piece("SEAL-9", freight=1000)
        with self.assertRaises(NotFoundError) as cm:
            self.svc.reduce_freight(undelivered.id, "DSP-X", 100)
        self.assertEqual(cm.exception.code, "PAYABLE_NOT_FOUND")

    def test_reduction_after_payment_creates_overpaid(self):
        """已打款后调减 → 产生多付款，交付事实不受影响。"""
        self._settle_and_pay(self.carrier1, "SET-1")
        self.assertEqual(self.svc.piece_payable(self.p.id)["settled_amount"], 10000)
        self.svc.reduce_freight(self.p.id, "DSP-LATE", 4000)
        view = self.svc.piece_payable(self.p.id)
        self.assertEqual(view["adjusted_amount"], 6000)
        self.assertEqual(view["overpaid"], 4000)
        # 交付事实始终有效
        self.assertEqual(self.svc.pieces[self.p.id].custody.value, "DELIVERED")


class TestSettlement(FinanceTestBase):
    def test_no_unpaid_creates_no_batch_and_replays(self):
        result = self.svc.initiate_settlement(self.carrier1.id, "SET-0")
        self.assertFalse(result["created"])
        self.assertEqual(result["reason"], "NO_UNPAID")
        self.assertEqual(len(self.svc.finance.batches), 0)
        # 重复发起返回原处理结果
        again = self.svc.initiate_settlement(self.carrier1.id, "SET-0")
        self.assertTrue(again["replayed"])
        self.assertFalse(again["created"])

    def test_request_no_cannot_be_reused_by_other_carrier(self):
        p = self._piece("SEAL-1", freight=1000)
        self._deliver(self.drv1, [p], "RPT-D1")
        self.svc.initiate_settlement(self.carrier1.id, "SET-1")
        with self.assertRaises(ConflictError) as cm:
            self.svc.initiate_settlement(self.carrier2.id, "SET-1")
        self.assertEqual(cm.exception.code, "SETTLEMENT_REQUEST_CONFLICT")

    def test_payment_success_books_batch(self):
        p1 = self._piece("SEAL-1", freight=5000)
        p2 = self._piece("SEAL-2", freight=3000)
        self._deliver(self.drv1, [p1, p2], "RPT-D1")
        result = self.svc.initiate_settlement(self.carrier1.id, "SET-1")
        batch = result["batch"]
        self.assertEqual(batch["status"], "PENDING_PAYMENT")
        self.assertEqual(batch["total_payment"], 8000)
        self.assertEqual(len(batch["payments"]), 2)
        # 打款端确定成功 → 回调入账
        self.svc.mock_payment_set_outcome(batch["batch_no"], "success")
        done = self.svc.apply_payment_result(batch["id"], "success")
        self.assertTrue(done["booked"])
        self.assertEqual(done["batch"]["status"], "PAID")
        self.assertEqual(self.svc.piece_payable(p1.id)["settled_amount"], 5000)
        self.assertEqual(self.svc.piece_payable(p2.id)["settled_amount"], 3000)
        # 重复送达同一结果 → 幂等，不重复入账
        again = self.svc.apply_payment_result(batch["id"], "success")
        self.assertTrue(again["replayed"])
        self.assertEqual(self.svc.piece_payable(p1.id)["settled_amount"], 5000)

    def test_payment_failure_books_nothing_and_retry(self):
        p = self._piece("SEAL-1", freight=5000)
        self._deliver(self.drv1, [p], "RPT-D1")
        batch = self.svc.initiate_settlement(self.carrier1.id, "SET-1")["batch"]
        self.svc.mock_payment_set_outcome(batch["batch_no"], "failure")
        done = self.svc.apply_payment_result(batch["id"], "failure")
        self.assertEqual(done["batch"]["status"], "FAILED")
        self.assertFalse(done["booked"])
        # 打款与抵扣均不入账
        self.assertEqual(self.svc.piece_payable(p.id)["settled_amount"], 0)
        # 失败批次不算未决，可重新发起结算
        batch2 = self.svc.initiate_settlement(self.carrier1.id, "SET-2")["batch"]
        self.assertEqual(batch2["total_payment"], 5000)
        self.svc.mock_payment_set_outcome(batch2["batch_no"], "success")
        self.svc.apply_payment_result(batch2["id"], "success")
        self.assertEqual(self.svc.piece_payable(p.id)["settled_amount"], 5000)

    def test_pending_batch_blocks_new_settlement(self):
        p = self._piece("SEAL-1", freight=5000)
        self._deliver(self.drv1, [p], "RPT-D1")
        self.svc.initiate_settlement(self.carrier1.id, "SET-1")
        with self.assertRaises(ConflictError) as cm:
            self.svc.initiate_settlement(self.carrier1.id, "SET-2")
        self.assertEqual(cm.exception.code, "CARRIER_BATCH_PENDING")

    def test_inflight_batch_frozen_against_new_events(self):
        """等待期间的新交付或调减进入后续结算，不能改变在途批次。"""
        p1 = self._piece("SEAL-1", freight=10000)
        self._deliver(self.drv1, [p1], "RPT-D1")
        batch = self.svc.initiate_settlement(self.carrier1.id, "SET-1")["batch"]
        # 等待期间：调减 p1 + 新交付 p2
        self.svc.reduce_freight(p1.id, "DSP-1", 3000)
        p2 = self._piece("SEAL-2", freight=2000)
        self._deliver(self.drv1, [p2], "RPT-D2")
        # 在途批次明细不变
        view = self.svc.get_batch(batch["id"])
        self.assertEqual(view["total_payment"], 10000)
        self.assertEqual(view["payments"],
                         [{"piece_id": p1.id, "amount": 10000}])
        # 打款成功按原明细入账 → p1 多付 3000
        self.svc.mock_payment_set_outcome(batch["batch_no"], "success")
        self.svc.apply_payment_result(batch["id"], "success")
        self.assertEqual(self.svc.piece_payable(p1.id)["overpaid"], 3000)
        # 后续结算：p2 未付 2000，被 p1 多付 3000 抵扣 → 全额抵扣结清
        result2 = self.svc.initiate_settlement(self.carrier1.id, "SET-2")
        batch2 = result2["batch"]
        self.assertEqual(batch2["status"], "SETTLED")
        self.assertEqual(batch2["total_payment"], 0)
        self.assertEqual(batch2["offsets"], [{
            "unpaid_piece_id": p2.id, "overpaid_piece_id": p1.id,
            "amount": 2000}])
        self.assertEqual(self.svc.piece_payable(p2.id)["settled_amount"], 2000)
        self.assertEqual(self.svc.piece_payable(p1.id)["overpaid"], 1000)

    def test_offset_order_and_partial_payment(self):
        """抵扣双方按交付接受顺序使用；抵扣后剩余未付才打款。"""
        pa = self._piece("SEAL-A", freight=1000, piece_id="pc_a")
        # pa 先交付并结清：打款 1000
        self._deliver(self.drv1, [pa], "RPT-D1")
        self._settle_and_pay(self.carrier1, "SET-1")
        # pa 调减 400 → 多付 400
        self.svc.reduce_freight(pa.id, "DSP-1", 400)
        # pb、pc 随后同次交付（乱序），seq 按 piece_id：pb < pc
        pb = self._piece("SEAL-B", freight=500, piece_id="pc_b")
        pc = self._piece("SEAL-C", freight=300, piece_id="pc_c")
        self._deliver(self.drv1, [pc, pb], "RPT-D2")
        # 结算：unpaid=[pb 500, pc 300]，overpaid=[pa 400]
        # 抵扣 pb←pa 400，pb 剩 100 打款，pc 全额打款 300
        result = self.svc.initiate_settlement(self.carrier1.id, "SET-2")
        batch = result["batch"]
        self.assertEqual(batch["offsets"], [{
            "unpaid_piece_id": pb.id, "overpaid_piece_id": pa.id,
            "amount": 400}])
        self.assertEqual(batch["payments"], [
            {"piece_id": pb.id, "amount": 100},
            {"piece_id": pc.id, "amount": 300}])
        self.assertEqual(batch["total_payment"], 400)
        self.svc.mock_payment_set_outcome(batch["batch_no"], "success")
        self.svc.apply_payment_result(batch["id"], "success")
        # 抵扣同步计入两件货：pa 已结算减少 400，pb 增加 400+100
        self.assertEqual(self.svc.piece_payable(pa.id)["settled_amount"], 600)
        self.assertEqual(self.svc.piece_payable(pa.id)["overpaid"], 0)
        self.assertEqual(self.svc.piece_payable(pb.id)["settled_amount"], 500)
        self.assertEqual(self.svc.piece_payable(pc.id)["settled_amount"], 300)

    def test_full_offset_settles_without_payment(self):
        pa = self._piece("SEAL-A", freight=1000, piece_id="pc_a")
        pb = self._piece("SEAL-B", freight=600, piece_id="pc_b")
        self._deliver(self.drv1, [pa, pb], "RPT-D1")
        # 先为 pa 打款 1000，再调减 1000 → 多付 1000
        result = self.svc.initiate_settlement(self.carrier1.id, "SET-1")
        batch = result["batch"]
        # SET-1 包含 pa、pb 两件未付 → 先全部打款
        self.assertEqual(batch["total_payment"], 1600)
        self.svc.mock_payment_set_outcome(batch["batch_no"], "success")
        self.svc.apply_payment_result(batch["id"], "success")
        self.svc.reduce_freight(pa.id, "DSP-1", 1000)
        # pb 调减 600 → 多付 600；此时没有未付款 → 不生成批次
        self.svc.reduce_freight(pb.id, "DSP-2", 600)
        none = self.svc.initiate_settlement(self.carrier1.id, "SET-2")
        self.assertFalse(none["created"])
        # 新交付 pc 未付 600 → 全额被 pa/pb 的多付抵扣（按交付顺序 pa 先）
        pc = self._piece("SEAL-C", freight=600, piece_id="pc_c")
        self._deliver(self.drv1, [pc], "RPT-D2")
        result3 = self.svc.initiate_settlement(self.carrier1.id, "SET-3")
        batch3 = result3["batch"]
        self.assertEqual(batch3["status"], "SETTLED")
        self.assertEqual(batch3["total_payment"], 0)
        self.assertEqual(batch3["offsets"], [{
            "unpaid_piece_id": pc.id, "overpaid_piece_id": pa.id,
            "amount": 600}])
        # 全额抵扣立即入账
        self.assertEqual(self.svc.piece_payable(pc.id)["settled_amount"], 600)
        self.assertEqual(self.svc.piece_payable(pa.id)["overpaid"], 400)
        self.assertEqual(self.svc.piece_payable(pb.id)["overpaid"], 600)


class TestPaymentResultChannels(FinanceTestBase):
    def setUp(self):
        super().setUp()
        self.p = self._piece("SEAL-1", freight=5000)
        self._deliver(self.drv1, [self.p], "RPT-D1")
        self.batch = self.svc.initiate_settlement(
            self.carrier1.id, "SET-1")["batch"]

    def test_result_before_outcome_registered_rejected(self):
        """先记录结果再送达：打款端未确定时回调被拒绝。"""
        with self.assertRaises(StateError) as cm:
            self.svc.apply_payment_result(self.batch["id"], "success")
        self.assertEqual(cm.exception.code, "PAYMENT_OUTCOME_UNKNOWN")

    def test_contradictory_result_not_overriding(self):
        self.svc.mock_payment_set_outcome(self.batch["batch_no"], "success")
        with self.assertRaises(ConflictError) as cm:
            self.svc.apply_payment_result(self.batch["id"], "failure")
        self.assertEqual(cm.exception.code, "PAYMENT_RESULT_CONFLICT")
        # 打款端也不允许矛盾登记
        with self.assertRaises(ConflictError) as cm2:
            self.svc.mock_payment_set_outcome(self.batch["batch_no"], "failure")
        self.assertEqual(cm2.exception.code, "PAYMENT_OUTCOME_CONFLICT")
        # 正常入账后，矛盾结果仍被拒绝且不改变状态
        self.svc.apply_payment_result(self.batch["id"], "success")
        with self.assertRaises(ConflictError):
            self.svc.apply_payment_result(self.batch["id"], "failure")
        self.assertEqual(self.svc.get_batch(self.batch["id"])["status"], "PAID")
        self.assertEqual(self.svc.piece_payable(self.p.id)["settled_amount"], 5000)

    def test_collect_after_lost_notification(self):
        """结果通知丢失：主动 collect 从打款端取得原结果收尾。"""
        self.svc.mock_payment_set_outcome(self.batch["batch_no"], "failure")
        got = self.svc.collect_payment_result(self.batch["id"])
        self.assertTrue(got["collected"])
        self.assertEqual(got["batch"]["status"], "FAILED")
        # 再次 collect 幂等
        again = self.svc.collect_payment_result(self.batch["id"])
        self.assertFalse(again["collected"])

    def test_collect_waits_when_outcome_unknown(self):
        got = self.svc.collect_payment_result(self.batch["id"])
        self.assertFalse(got["collected"])
        self.assertEqual(got["batch"]["status"], "PENDING_PAYMENT")

    def test_mock_gateway_rejects_duplicate_payment_request(self):
        """同一批次不能重复打款：同编号同金额幂等，不同金额冲突。"""
        gw = self.svc.finance.payments
        rec = gw.request_payment("PB-X", 100)
        again = gw.request_payment("PB-X", 100)
        self.assertEqual(again["amount"], 100)
        self.assertEqual(again["request_count"], 2)  # 记录但不产生第二笔
        with self.assertRaises(ConflictError) as cm:
            gw.request_payment("PB-X", 200)
        self.assertEqual(cm.exception.code, "PAYMENT_REQUEST_CONFLICT")


if __name__ == "__main__":
    unittest.main(verbosity=2)
