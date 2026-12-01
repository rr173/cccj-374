"""持久化恢复测试：进程重启后货运与结算状态均可继续查询和办理。"""

from __future__ import annotations

import os
import tempfile
import unittest

from handover.persistence import JsonFileStore
from handover.service import HandoverService


class PersistenceTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "state.json")

    def _new_service(self) -> HandoverService:
        """模拟进程重启：从同一快照文件构造全新服务实例。"""
        return HandoverService(store=JsonFileStore(self.path))

    def _seed_freight_flow(self, svc: HandoverService):
        st_a = svc.register_station("STA")
        st_b = svc.register_station("STB")
        car = svc.register_car("C001")
        drv = svc.register_driver("赵司机", car.id)
        wb = svc.register_waybill("WB-1", st_a.id, st_b.id)
        carrier = svc.register_carrier("CARR-1", "顺达承运")
        svc.assign_car_carrier(car.id, carrier.id)
        return st_a, st_b, car, drv, wb, carrier


class TestRestartRecovery(PersistenceTestBase):
    def test_handover_state_survives_restart(self):
        svc = self._new_service()
        st_a, st_b, car, drv, wb, carrier = self._seed_freight_flow(svc)
        p1 = svc.register_piece(wb.id, "SEAL-1", car.id)
        p2 = svc.register_piece(wb.id, "SEAL-2", car.id)
        svc.report_delivered(drv.id, [p1.id], "RPT-D1")

        svc2 = self._new_service()
        # 货运状态完整恢复
        status = svc2.waybill_status(wb.id)
        self.assertEqual(status["delivered_pieces"], 1)
        self.assertEqual(status["outstanding_piece_ids"], [p2.id])
        trace = svc2.piece_trace(p1.id)
        self.assertEqual(trace["piece"]["custody"], "DELIVERED")
        self.assertEqual([e["event_type"] for e in trace["events"]],
                         ["PIECE_REGISTERED", "DELIVERED"])
        # 幂等报告记录也恢复：补传仍回放首次响应
        replay = svc2.report_delivered(drv.id, [p1.id], "RPT-D1")
        self.assertTrue(replay["replayed"])
        # 回执编号不重复
        svc2.report_delivered(drv.id, [p2.id], "RPT-D2")
        kinds = [r["receipt_no"] for r in svc2.receipts.list_receipts()]
        self.assertEqual(len(kinds), len(set(kinds)))

    def test_finance_state_survives_restart(self):
        svc = self._new_service()
        st_a, st_b, car, drv, wb, carrier = self._seed_freight_flow(svc)
        p = svc.register_piece(wb.id, "SEAL-1", car.id)
        svc.register_freight(p.id, 10000)
        svc.report_delivered(drv.id, [p.id], "RPT-D1")
        svc.reduce_freight(p.id, "DSP-1", 2000)

        svc2 = self._new_service()
        view = svc2.piece_payable(p.id)
        self.assertEqual(view["agreed_amount"], 10000)
        self.assertEqual(view["adjusted_amount"], 8000)
        self.assertEqual(view["unpaid"], 8000)
        # 调减幂等记录恢复：同编号同内容仍返回原结果
        again = svc2.reduce_freight(p.id, "DSP-1", 2000)
        self.assertTrue(again["replayed"])
        # 结算发起幂等记录恢复
        result = svc2.initiate_settlement(carrier.id, "SET-1")
        self.assertTrue(result["created"])
        svc3 = self._new_service()
        replay = svc3.initiate_settlement(carrier.id, "SET-1")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["batch"]["id"], result["batch"]["id"])

    def test_recover_pending_payment_and_finalize(self):
        """关键场景：模拟打款已确定、结算尚未入账 → 重启后取得原结果收尾。"""
        svc = self._new_service()
        st_a, st_b, car, drv, wb, carrier = self._seed_freight_flow(svc)
        p = svc.register_piece(wb.id, "SEAL-1", car.id)
        svc.register_freight(p.id, 5000)
        svc.report_delivered(drv.id, [p.id], "RPT-D1")
        batch = svc.initiate_settlement(carrier.id, "SET-1")["batch"]
        # 打款端先确定结果，但服务尚未收尾就“宕机”
        svc.mock_payment_set_outcome(batch["batch_no"], "success")
        self.assertEqual(svc.get_batch(batch["id"])["status"], "PENDING_PAYMENT")

        # 重启恢复：批次仍在途，打款端结果仍在
        svc2 = self._new_service()
        self.assertEqual(svc2.get_batch(batch["id"])["status"],
                         "PENDING_PAYMENT")
        record = svc2.mock_payment_record(batch["batch_no"])
        self.assertEqual(record["outcome"], "success")
        self.assertEqual(record["amount"], 5000)
        # 主动 collect 取得原结果并入账
        got = svc2.collect_payment_result(batch["id"])
        self.assertTrue(got["collected"])
        self.assertEqual(got["batch"]["status"], "PAID")
        self.assertEqual(svc2.piece_payable(p.id)["settled_amount"], 5000)

        # 再次重启：入账结果保持，重复 collect 幂等
        svc3 = self._new_service()
        self.assertEqual(svc3.get_batch(batch["id"])["status"], "PAID")
        self.assertEqual(svc3.piece_payable(p.id)["settled_amount"], 5000)
        again = svc3.collect_payment_result(batch["id"])
        self.assertFalse(again["collected"])

    def test_recover_with_failed_batch_allows_new_settlement(self):
        svc = self._new_service()
        st_a, st_b, car, drv, wb, carrier = self._seed_freight_flow(svc)
        p = svc.register_piece(wb.id, "SEAL-1", car.id)
        svc.register_freight(p.id, 5000)
        svc.report_delivered(drv.id, [p.id], "RPT-D1")
        batch = svc.initiate_settlement(carrier.id, "SET-1")["batch"]
        svc.mock_payment_set_outcome(batch["batch_no"], "failure")
        svc.apply_payment_result(batch["id"], "failure")

        svc2 = self._new_service()
        self.assertEqual(svc2.get_batch(batch["id"])["status"], "FAILED")
        self.assertEqual(svc2.piece_payable(p.id)["settled_amount"], 0)
        # 失败未入账，恢复后可重新结算
        result = svc2.initiate_settlement(carrier.id, "SET-2")
        self.assertTrue(result["created"])
        self.assertEqual(result["batch"]["total_payment"], 5000)

    def test_settled_offset_batch_survives_restart(self):
        svc = self._new_service()
        st_a, st_b, car, drv, wb, carrier = self._seed_freight_flow(svc)
        pa = svc.register_piece(wb.id, "SEAL-A", car.id)
        svc.register_freight(pa.id, 1000)
        svc.report_delivered(drv.id, [pa.id], "RPT-D1")
        batch = svc.initiate_settlement(carrier.id, "SET-1")["batch"]
        svc.mock_payment_set_outcome(batch["batch_no"], "success")
        svc.apply_payment_result(batch["id"], "success")
        svc.reduce_freight(pa.id, "DSP-1", 1000)  # pa 多付 1000
        pb = svc.register_piece(wb.id, "SEAL-B", car.id)
        svc.register_freight(pb.id, 600)
        svc.report_delivered(drv.id, [pb.id], "RPT-D2")
        result = svc.initiate_settlement(carrier.id, "SET-2")
        self.assertEqual(result["batch"]["status"], "SETTLED")

        svc2 = self._new_service()
        self.assertEqual(svc2.piece_payable(pb.id)["settled_amount"], 600)
        self.assertEqual(svc2.piece_payable(pa.id)["overpaid"], 400)
        batch_view = svc2.get_batch(result["batch"]["id"])
        self.assertEqual(batch_view["offsets"], [{
            "unpaid_piece_id": pb.id, "overpaid_piece_id": pa.id,
            "amount": 600}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
