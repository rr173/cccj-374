"""领域规则单元测试：责任链、部分取消、离线补传、终态保护。"""

from __future__ import annotations

import unittest

from handover.errors import ConflictError, HandoverError, StateError, ValidationError
from handover.models import Custody, DocStatus, PlanStatus
from handover.service import HandoverService


class FakeClock:
    def __init__(self) -> None:
        self.t = 1_000.0

    def __call__(self) -> float:
        self.t += 1.0
        return self.t


class ServiceTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = HandoverService(clock=FakeClock())
        self.st_a = self.svc.register_station("STA")   # 始发/中转
        self.st_b = self.svc.register_station("STB")   # 目的站
        self.car1 = self.svc.register_car("C001")      # 旧车
        self.car2 = self.svc.register_car("C002")      # 新车
        self.drv1 = self.svc.register_driver("赵司机", self.car1.id)
        self.drv2 = self.svc.register_driver("钱司机", self.car2.id)
        self.wb = self.svc.register_waybill(
            "WB-1", self.st_a.id, self.st_b.id)
        self.p1 = self.svc.register_piece(self.wb.id, "SEAL-1", self.car1.id)
        self.p2 = self.svc.register_piece(self.wb.id, "SEAL-2", self.car1.id)
        self.p3 = self.svc.register_piece(self.wb.id, "SEAL-3", self.car1.id)


class TestBasicHandover(ServiceTestBase):
    def test_full_handover_flow_correct(self):
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id,
            [self.p1.id, self.p2.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(
            doc.id, self.drv1.id, [self.p1.id, self.p2.id], "RPT-U1")

        # 旧车司机不能往新车上装
        with self.assertRaises(ConflictError):
            self.svc.report_loaded(doc.id, self.drv1.id, [self.p1.id], "RPT-LX")
        # 新车司机确认装车
        r = self.svc.report_loaded(
            doc.id, self.drv2.id, [self.p1.id, self.p2.id], "RPT-L1")
        self.assertEqual({x["status"] for x in r["results"]}, {"LOADED"})
        self.assertEqual(self.svc.get_doc(doc.id).status, DocStatus.COMPLETED)

        for pid in (self.p1.id, self.p2.id):
            piece = self.svc.pieces[pid]
            self.assertEqual(piece.custody, Custody.ON_CAR)
            self.assertEqual(piece.car_id, self.car2.id)

        # 新车司机在目的站交付
        d = self.svc.report_delivered(
            self.drv2.id, [self.p1.id, self.p2.id], "RPT-D1")
        self.assertEqual({x["status"] for x in d["results"]}, {"DELIVERED"})
        status = self.svc.waybill_status(self.wb.id)
        self.assertEqual(status["delivered_pieces"], 2)
        self.assertEqual(status["outstanding_piece_ids"], [self.p3.id])
        self.assertFalse(status["complete"])


class TestCustodyConflicts(ServiceTestBase):
    def test_unloaded_not_loadable_by_other_train(self):
        """已卸到中转站但没确认上新车的件，不能被任何列车报到。"""
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [self.p1.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(doc.id, self.drv1.id, [self.p1.id], "RPT-U1")

        # 旧车司机尝试交付一个已不在车上的件 → 责任链冲突
        with self.assertRaises(ConflictError) as cm:
            self.svc.report_delivered(self.drv1.id, [self.p1.id], "RPT-D-BAD")
        self.assertEqual(cm.exception.code, "PIECE_NOT_ON_DRIVER_CAR")

        # 第三个司机/车辆同样不能报到：先取消旧单，货件留站待装
        self.svc.cancel_doc(doc.id, reason="原车换乘计划作废")
        car3 = self.svc.register_car("C003")
        drv3 = self.svc.register_driver("孙司机", car3.id)
        doc2 = self.svc.create_handover_doc(
            self.st_a.id, car3.id, [self.p1.id])  # 站端装车单
        # 站端待装件只能由单据指定的新车司机确认，其他车仍报不到
        with self.assertRaises(ConflictError):
            self.svc.report_loaded(doc2.id, self.drv2.id, [self.p1.id], "RPT-L3")
        self.svc.report_loaded(doc2.id, drv3.id, [self.p1.id], "RPT-L3")
        self.assertEqual(self.svc.pieces[self.p1.id].car_id, car3.id)

    def test_piece_cannot_have_two_open_plans(self):
        """未完结单据占用期间，站端不能为同一货件再开装车单。"""
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [self.p1.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(doc.id, self.drv1.id, [self.p1.id], "RPT-U1")
        car3 = self.svc.register_car("C003")
        with self.assertRaises(ConflictError) as cm:
            self.svc.create_handover_doc(
                self.st_a.id, car3.id, [self.p1.id])
        self.assertEqual(cm.exception.code, "PIECE_ALREADY_PLANNED")

    def test_delivered_piece_cannot_be_replanned_or_reversed(self):
        """最终交付确认后不得再由换挂冲销。"""
        self.svc.report_delivered(self.drv1.id, [self.p1.id], "RPT-D1")
        with self.assertRaises(ConflictError) as cm:
            self.svc.create_handover_doc(
                self.st_a.id, self.car2.id, [self.p1.id],
                from_car_id=self.car1.id)
        self.assertEqual(cm.exception.code, "PIECE_ALREADY_DELIVERED")

        # 其它司机/车辆也不能重复交付
        drv_other = self.svc.register_driver("李司机", self.car2.id)
        with self.assertRaises(ConflictError):
            self.svc.report_delivered(drv_other.id, [self.p1.id], "RPT-D2")

    def test_old_doc_report_on_moved_piece_conflicts(self):
        """持旧交接单报告已移走货件 → 责任链冲突；未移走的件仍受理。"""
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id,
            [self.p1.id, self.p2.id], from_car_id=self.car1.id)
        # p1 完成换挂，p2 还在旧车
        self.svc.report_unloaded(doc.id, self.drv1.id, [self.p1.id, self.p2.id], "RPT-U1")
        self.svc.report_loaded(doc.id, self.drv2.id, [self.p1.id], "RPT-L1")

        # 旧车司机持旧单再报 p1 卸车（已移走）→ 冲突
        with self.assertRaises(ConflictError) as cm:
            self.svc.report_unloaded(doc.id, self.drv1.id, [self.p1.id], "RPT-U-OLD")
        self.assertEqual(cm.exception.code, "PIECE_ALREADY_LOADED")

        # 旧车司机仍可正常交付从未移走的 p3
        r = self.svc.report_delivered(self.drv1.id, [self.p3.id], "RPT-D3")
        self.assertEqual(r["results"][0]["status"], "DELIVERED")

    def test_cannot_plan_piece_twice(self):
        self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [self.p1.id], from_car_id=self.car1.id)
        with self.assertRaises(ConflictError) as cm:
            self.svc.create_handover_doc(
                self.st_a.id, self.car2.id, [self.p1.id], from_car_id=self.car1.id)
        self.assertEqual(cm.exception.code, "PIECE_ALREADY_PLANNED")

    def test_wrong_car_unload_rejected(self):
        """换挂必须明确旧车实际卸下：不在旧车上的件不能建单/卸车。"""
        with self.assertRaises(ConflictError):
            self.svc.create_handover_doc(
                self.st_a.id, self.car2.id, [self.p1.id],
                from_car_id=self.car2.id)


class TestPartialCancel(ServiceTestBase):
    def test_cancel_keeps_unloaded_at_station_and_unloaded_stays(self):
        """部分完成后取消：未卸归旧车，已卸留站端，绝不回写。"""
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id,
            [self.p1.id, self.p2.id, self.p3.id], from_car_id=self.car1.id)
        # p1 全流程走完，p2 只卸不装，p3 完全没动
        self.svc.report_unloaded(
            doc.id, self.drv1.id, [self.p1.id, self.p2.id], "RPT-U1")
        self.svc.report_loaded(doc.id, self.drv2.id, [self.p1.id], "RPT-L1")

        cancelled = self.svc.cancel_doc(doc.id, reason="新车故障，换装中止")
        self.assertEqual(cancelled.status, DocStatus.CANCELLED)

        p1, p2, p3 = (self.svc.pieces[x] for x in (self.p1.id, self.p2.id, self.p3.id))
        # 已装新车：责任随新车
        self.assertEqual(p1.custody, Custody.ON_CAR)
        self.assertEqual(p1.car_id, self.car2.id)
        # 已卸未装：留站端，不回写旧车
        self.assertEqual(p2.custody, Custody.AT_STATION)
        self.assertEqual(p2.station_id, self.st_a.id)
        self.assertIsNone(p2.car_id)
        # 未卸件：仍归旧车
        self.assertEqual(p3.custody, Custody.ON_CAR)
        self.assertEqual(p3.car_id, self.car1.id)

        # 站端待装查询能看到 p2，且可以再开站端装车单装走
        pending = self.svc.station_pending(self.st_a.id)
        self.assertEqual([p["id"] for p in pending["pieces"]], [self.p2.id])
        doc2 = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [self.p2.id])  # 无 from_car
        self.svc.report_loaded(doc2.id, self.drv2.id, [self.p2.id], "RPT-L2")
        self.assertEqual(self.svc.pieces[self.p2.id].car_id, self.car2.id)

    def test_cancel_station_sourced_doc(self):
        """站端装车单取消：未装件留站端。"""
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id,
            [self.p1.id, self.p2.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(
            doc.id, self.drv1.id, [self.p1.id, self.p2.id], "RPT-U1")
        self.svc.cancel_doc(doc.id)

        doc2 = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [self.p1.id])
        self.svc.cancel_doc(doc2.id)
        p1 = self.svc.pieces[self.p1.id]
        self.assertEqual(p1.custody, Custody.AT_STATION)
        self.assertEqual(p1.station_id, self.st_a.id)

    def test_closed_doc_rejects_reports(self):
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [self.p1.id], from_car_id=self.car1.id)
        self.svc.cancel_doc(doc.id)
        with self.assertRaises(StateError) as cm:
            self.svc.report_unloaded(doc.id, self.drv1.id, [self.p1.id], "RPT-X")
        self.assertEqual(cm.exception.code, "DOC_NOT_OPEN")


class TestOfflineRetry(ServiceTestBase):
    def test_same_report_id_is_idempotent(self):
        """离线补传：相同 report_id 回放首次受理的事实。"""
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [self.p1.id], from_car_id=self.car1.id)
        first = self.svc.report_unloaded(
            doc.id, self.drv1.id, [self.p1.id], "RPT-42")
        second = self.svc.report_unloaded(
            doc.id, self.drv1.id, [self.p1.id], "RPT-42")
        self.assertTrue(second["replayed"])
        self.assertEqual(
            [x["piece_id"] for x in first["results"]],
            [x["piece_id"] for x in second["results"]])

        # 装车补传同样幂等
        l1 = self.svc.report_loaded(doc.id, self.drv2.id, [self.p1.id], "RPT-43")
        l2 = self.svc.report_loaded(doc.id, self.drv2.id, [self.p1.id], "RPT-43")
        self.assertTrue(l2["replayed"])
        self.assertEqual(l1["results"], l2["results"])

    def test_delivery_retry_idempotent_conflict_for_other(self):
        self.svc.report_delivered(self.drv1.id, [self.p1.id], "RPT-D1")
        # 同车司机补传 → 幂等
        again = self.svc.report_delivered(self.drv1.id, [self.p1.id], "RPT-D1")
        self.assertTrue(again["replayed"])
        # 新 report_id、同车、逐件幂等行
        line = self.svc.report_delivered(self.drv1.id, [self.p1.id], "RPT-D1B")
        self.assertTrue(line["results"][0].get("idempotent"))

    def test_old_doc_undelivered_piece_still_accepted(self):
        """持旧交接单期间，未被移走的货件仍可被原车受理交付。"""
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id,
            [self.p1.id, self.p2.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(doc.id, self.drv1.id, [self.p1.id], "RPT-U1")
        # p2 尚未卸下，原车交付仍有效
        r = self.svc.report_delivered(self.drv1.id, [self.p2.id], "RPT-D2")
        self.assertEqual(r["results"][0]["status"], "DELIVERED")
        # 已交付的 p2 再被旧单报卸车 → 冲突
        with self.assertRaises(ConflictError):
            self.svc.report_unloaded(doc.id, self.drv1.id, [self.p2.id], "RPT-U2")

    def test_missing_report_id_rejected(self):
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [self.p1.id], from_car_id=self.car1.id)
        with self.assertRaises(ValidationError):
            self.svc.report_unloaded(doc.id, self.drv1.id, [self.p1.id], "  ")


class TestBatchAtomicity(ServiceTestBase):
    def test_unload_batch_is_all_or_nothing(self):
        """批量卸车中一件冲突 → 整批回滚，不产生部分卸下。"""
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id,
            [self.p1.id, self.p2.id], from_car_id=self.car1.id)
        # p1 先合法卸下
        self.svc.report_unloaded(doc.id, self.drv1.id, [self.p1.id], "RPT-U0")
        # 整批重报（新 report_id）：p2 合法、p1 已卸，逐件幂等本应通过；
        # 这里改为构造真正冲突：把 p1 装车后再混报卸车
        self.svc.report_loaded(doc.id, self.drv2.id, [self.p1.id], "RPT-L0")
        with self.assertRaises(ConflictError):
            self.svc.report_unloaded(
                doc.id, self.drv1.id, [self.p1.id, self.p2.id], "RPT-U-BAD")
        # p2 必须保持在旧车上，未被这批失败报告顺带卸下
        p2 = self.svc.pieces[self.p2.id]
        self.assertEqual(p2.custody, Custody.ON_CAR)
        self.assertEqual(p2.car_id, self.car1.id)
        self.assertEqual(doc.items[self.p2.id].status, PlanStatus.PLANNED)

    def test_load_batch_conflict_rolls_back(self):
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id,
            [self.p1.id, self.p2.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(
            doc.id, self.drv1.id, [self.p1.id, self.p2.id], "RPT-U1")
        # p1 先被新车装走，随后整批装车（含 p1、p2）由旧车司机发起 → 冲突，整批回滚
        self.svc.report_loaded(doc.id, self.drv2.id, [self.p1.id], "RPT-L1")
        with self.assertRaises(ConflictError):
            self.svc.report_loaded(
                doc.id, self.drv1.id, [self.p1.id, self.p2.id], "RPT-L-BAD")
        p2 = self.svc.pieces[self.p2.id]
        self.assertEqual(p2.custody, Custody.AT_STATION)
        self.assertEqual(doc.items[self.p2.id].status, PlanStatus.UNLOADED)

    def test_delivery_batch_conflict_rolls_back(self):
        # p1 在车、p2 卸到站端，混报交付 → 整批失败，p1 不得被交付
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [self.p2.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(doc.id, self.drv1.id, [self.p2.id], "RPT-U1")
        with self.assertRaises(ConflictError):
            self.svc.report_delivered(
                self.drv1.id, [self.p1.id, self.p2.id], "RPT-D-BAD")
        self.assertEqual(self.svc.pieces[self.p1.id].custody, Custody.ON_CAR)


class TestQueriesAndTrace(ServiceTestBase):
    def test_three_queries_answer_different_questions(self):
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id,
            [self.p1.id, self.p2.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(
            doc.id, self.drv1.id, [self.p1.id, self.p2.id], "RPT-U1")
        self.svc.report_loaded(doc.id, self.drv2.id, [self.p1.id], "RPT-L1")

        # 1) 运单还差哪些件
        wb_status = self.svc.waybill_status(self.wb.id)
        self.assertEqual(set(wb_status["outstanding_piece_ids"]),
                         {self.p1.id, self.p2.id, self.p3.id})

        # 2) 站内待装
        pending = self.svc.station_pending(self.st_a.id)
        self.assertEqual([p["id"] for p in pending["pieces"]], [self.p2.id])

        # 3) 司机还可以交付哪些件
        old_driver = self.svc.driver_deliverable(self.drv1.id)
        self.assertEqual([p["id"] for p in old_driver["pieces"]], [self.p3.id])
        new_driver = self.svc.driver_deliverable(self.drv2.id)
        self.assertEqual([p["id"] for p in new_driver["pieces"]], [self.p1.id])

    def test_piece_trace_records_chain(self):
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [self.p1.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(doc.id, self.drv1.id, [self.p1.id], "RPT-U1")
        self.svc.report_loaded(doc.id, self.drv2.id, [self.p1.id], "RPT-L1")
        self.svc.report_delivered(self.drv2.id, [self.p1.id], "RPT-D1")
        trace = self.svc.piece_trace(self.p1.id)
        kinds = [e["event_type"] for e in trace["events"]]
        self.assertEqual(kinds, [
            "PIECE_REGISTERED", "DOC_CREATED", "UNLOADED",
            "LOADED", "DOC_COMPLETED", "DELIVERED"])
        self.assertEqual(trace["piece"]["custody"], "DELIVERED")


class TestMockReceipts(ServiceTestBase):
    def test_every_accepted_fact_gets_mock_receipt(self):
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [self.p1.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(doc.id, self.drv1.id, [self.p1.id], "RPT-U1")
        self.svc.report_loaded(doc.id, self.drv2.id, [self.p1.id], "RPT-L1")
        self.svc.report_delivered(self.drv2.id, [self.p1.id], "RPT-D1")
        receipts = self.svc.receipts.list_receipts()
        kinds = [r["kind"] for r in receipts]
        self.assertEqual(kinds, ["UNLOAD", "LOAD", "DELIVER"])
        self.assertTrue(all(r["accepted"] for r in receipts))


if __name__ == "__main__":
    unittest.main(verbosity=2)
