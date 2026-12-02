"""调度订舱领域规则测试：车次、订舱、发车/到站、自动改签、幂等与持久化。"""

from __future__ import annotations

import os
import tempfile
import unittest

from handover.dispatch import BookingStatus, TrainStatus
from handover.errors import ConflictError, HandoverError, StateError, ValidationError
from handover.models import Custody
from handover.persistence import JsonFileStore
from handover.service import HandoverService


class DispatchTestBase(unittest.TestCase):
    """三站（A→B→C）、三车、三司机、一条 A→C 运单与若干货件。"""

    def setUp(self) -> None:
        self.svc = HandoverService()
        self.st_a = self.svc.register_station("STA")
        self.st_b = self.svc.register_station("STB")
        self.st_c = self.svc.register_station("STC")
        self.car1 = self.svc.register_car("C001")
        self.car2 = self.svc.register_car("C002")
        self.car3 = self.svc.register_car("C003")
        self.drv1 = self.svc.register_driver("赵司机", self.car1.id)
        self.drv2 = self.svc.register_driver("钱司机", self.car2.id)
        self.drv3 = self.svc.register_driver("孙司机", self.car3.id)
        self.wb = self.svc.register_waybill("WB-1", self.st_a.id, self.st_c.id)
        self._seal = 0
        self._op = 0

    # ---- 小工具 ----------------------------------------------------------

    def _op_no(self) -> str:
        self._op += 1
        return f"OP-{self._op}"

    def _new_piece(self) -> "object":
        self._seal += 1
        return self.svc.register_piece(self.wb.id, f"SEAL-{self._seal}",
                                       self.car1.id)

    def _stage(self, piece, station=None) -> None:
        """把货件卸到站内待装（走既有交接流程后取消单据）。"""
        station = station or self.st_a
        doc = self.svc.create_handover_doc(
            station.id, self.car2.id, [piece.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(doc.id, self.drv1.id, [piece.id],
                                 f"RPT-U-{piece.id}")
        self.svc.cancel_doc(doc.id, "卸下待装")

    def _staged_piece(self, station=None):
        piece = self._new_piece()
        self._stage(piece, station)
        return piece

    def _publish(self, train_no, car, origin, dest, dep, arr, capacity=2,
                 business_time=0, op_no=None):
        return self.svc.publish_train(
            op_no=op_no or self._op_no(), business_time=business_time,
            train_no=train_no, car_id=car.id,
            origin_station_id=origin.id, dest_station_id=dest.id,
            planned_departure=dep, planned_arrival=arr, capacity=capacity)

    def _book(self, piece, latest, business_time=0, op_no=None):
        return self.svc.create_booking(
            op_no=op_no or self._op_no(), business_time=business_time,
            piece_id=piece.id, latest_arrival=latest)

    def _booking_of(self, piece):
        return self.svc.bookings[piece.active_booking_id]


class TestTrainPublishing(DispatchTestBase):
    def test_publish_and_view_train(self):
        result = self._publish("G1", self.car1, self.st_a, self.st_b, 10, 50,
                               capacity=3)
        train = result["train"]
        self.assertEqual(train["status"], "SCHEDULED")
        self.assertEqual(train["remaining"], 3)
        self.assertIsNone(train["manifest"])  # 未发车无清单
        self.assertEqual(result["business_time"], 0)

    def test_publish_validation(self):
        # 车次编号重复
        self._publish("G1", self.car1, self.st_a, self.st_b, 10, 50)
        with self.assertRaises(ValidationError) as ctx:
            self._publish("G1", self.car2, self.st_a, self.st_b, 20, 60)
        self.assertEqual(ctx.exception.code, "TRAIN_NO_DUPLICATE")
        # 到达不晚于发车
        with self.assertRaises(ValidationError) as ctx:
            self._publish("G2", self.car1, self.st_a, self.st_b, 50, 50)
        self.assertEqual(ctx.exception.code, "INVALID_TIME")
        # 非整数时刻
        with self.assertRaises(ValidationError):
            self._publish("G3", self.car1, self.st_a, self.st_b, 10.5, 50)
        with self.assertRaises(ValidationError):
            self._publish("G3", self.car1, self.st_a, self.st_b, True, 50)
        # 容量必须为正整数
        with self.assertRaises(ValidationError) as ctx:
            self._publish("G3", self.car1, self.st_a, self.st_b, 10, 50,
                          capacity=0)
        self.assertEqual(ctx.exception.code, "INVALID_CAPACITY")
        # 起讫站相同
        with self.assertRaises(ValidationError) as ctx:
            self._publish("G3", self.car1, self.st_a, self.st_a, 10, 50)
        self.assertEqual(ctx.exception.code, "SAME_STATION")
        # 计划出发早于当前营业时刻
        self._publish("G9", self.car3, self.st_a, self.st_b, 100, 200,
                      business_time=100)
        with self.assertRaises(StateError) as ctx:
            self._publish("G10", self.car3, self.st_a, self.st_b, 50, 60,
                          business_time=100)
        self.assertEqual(ctx.exception.code, "DEPARTURE_IN_PAST")

    def test_business_time_never_regresses(self):
        self._publish("G1", self.car1, self.st_a, self.st_b, 100, 200,
                      business_time=100)
        with self.assertRaises(StateError) as ctx:
            self._publish("G2", self.car2, self.st_a, self.st_b, 100, 200,
                          business_time=99)
        self.assertEqual(ctx.exception.code, "BUSINESS_TIME_REGRESS")
        # 失败操作不推进营业时刻
        self.assertEqual(self.svc.dispatch_status()["business_time"], 100)

    def test_reschedule_and_cancel_only_before_departure(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50,
                      capacity=1)
        self._book(piece, latest=100)
        train_id = next(iter(self.svc.trains))
        # 改发到时间
        result = self.svc.reschedule_train(
            train_id, op_no=self._op_no(), business_time=0,
            planned_departure=20, planned_arrival=60)
        self.assertEqual(result["train"]["planned_departure"], 20)
        # 发车后不能改点也不能取消
        self.svc.confirm_departure(train_id, op_no=self._op_no(),
                                   business_time=20, piece_ids=[piece.id])
        with self.assertRaises(StateError) as ctx:
            self.svc.reschedule_train(train_id, op_no=self._op_no(),
                                      business_time=30,
                                      planned_departure=30, planned_arrival=70)
        self.assertEqual(ctx.exception.code, "TRAIN_NOT_SCHEDULED")
        with self.assertRaises(StateError) as ctx:
            self.svc.cancel_train(train_id, op_no=self._op_no(),
                                  business_time=30)
        self.assertEqual(ctx.exception.code, "TRAIN_NOT_SCHEDULED")


class TestBooking(DispatchTestBase):
    def test_book_single_leg_occupies_capacity(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50,
                      capacity=1)
        result = self._book(piece, latest=100)
        booking = result["booking"]
        self.assertEqual(booking["status"], "SCHEDULED")
        self.assertEqual(len(booking["legs"]), 1)
        self.assertEqual(booking["dest_station_id"], self.st_c.id)  # 目的站取自运单
        train = self.svc.list_trains()["trains"][0]
        self.assertEqual(train["occupied"], 1)
        self.assertEqual(train["remaining"], 0)

    def test_booking_preconditions(self):
        piece = self._new_piece()  # 仍在车上，未卸站
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50)
        # 非站内待装
        with self.assertRaises(ConflictError) as ctx:
            self._book(piece, latest=100)
        self.assertEqual(ctx.exception.code, "PIECE_NOT_AT_STATION")
        # 挂在未完结交接单上
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [piece.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(doc.id, self.drv1.id, [piece.id], "RPT-U-X")
        with self.assertRaises(ConflictError) as ctx:
            self._book(piece, latest=100)
        self.assertEqual(ctx.exception.code, "PIECE_ALREADY_PLANNED")
        self.svc.cancel_doc(doc.id)
        # 订舱成功
        self._book(piece, latest=100)
        # 重复订舱
        with self.assertRaises(ConflictError) as ctx:
            self._book(piece, latest=100)
        self.assertEqual(ctx.exception.code, "PIECE_ALREADY_BOOKED")

    def test_route_prefers_earliest_arrival(self):
        piece = self._staged_piece()
        # 直达晚到 vs 中转到早：先比到达时刻
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 200)
        self._publish("G2", self.car2, self.st_a, self.st_b, 10, 50)
        self._publish("G3", self.car3, self.st_b, self.st_c, 65, 100)
        booking = self._book(piece, latest=300)["booking"]
        self.assertEqual([l["train_no"] for l in booking["legs"]],
                         ["G2", "G3"])

    def test_route_prefers_fewer_legs_on_arrival_tie(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 100)
        self._publish("G2", self.car2, self.st_a, self.st_b, 10, 40)
        self._publish("G3", self.car3, self.st_b, self.st_c, 55, 100)
        booking = self._book(piece, latest=300)["booking"]
        self.assertEqual([l["train_no"] for l in booking["legs"]], ["G1"])

    def test_route_prefers_train_no_lexicographic_on_full_tie(self):
        piece = self._staged_piece()
        self._publish("G9", self.car1, self.st_a, self.st_c, 10, 100)
        self._publish("G2", self.car2, self.st_a, self.st_c, 10, 100)
        booking = self._book(piece, latest=300)["booking"]
        self.assertEqual([l["train_no"] for l in booking["legs"]], ["G2"])

    def test_transfer_requires_15_minutes(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_b, 10, 50)
        # 接续只有 14 分钟，不可用
        self._publish("G2", self.car2, self.st_b, self.st_c, 64, 90)
        # 接续 15 分钟，可用
        self._publish("G3", self.car3, self.st_b, self.st_c, 65, 95)
        booking = self._book(piece, latest=300)["booking"]
        self.assertEqual([l["train_no"] for l in booking["legs"]],
                         ["G1", "G3"])

    def test_first_leg_not_before_business_time(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50)
        self._publish("G2", self.car2, self.st_a, self.st_c, 20, 60)
        # 营业时刻 15：G1 计划出发 10 已过时，只能选 G2
        booking = self._book(piece, latest=300, business_time=15)["booking"]
        self.assertEqual([l["train_no"] for l in booking["legs"]], ["G2"])

    def test_deadline_is_inclusive(self):
        p1 = self._staged_piece()
        p2 = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 100)
        ok = self._book(p1, latest=100)["booking"]   # 到达=时限，含等号
        self.assertEqual(ok["status"], "SCHEDULED")
        miss = self._book(p2, latest=99)["booking"]  # 到达>时限，无解
        self.assertEqual(miss["status"], "UNSCHEDULED")

    def test_capacity_full_keeps_piece_unscheduled(self):
        p1 = self._staged_piece()
        p2 = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50,
                      capacity=1)
        self.assertEqual(self._book(p1, latest=100)["booking"]["status"],
                         "SCHEDULED")
        result = self._book(p2, latest=100)["booking"]
        self.assertEqual(result["status"], "UNSCHEDULED")
        self.assertEqual(result["legs"], [])  # 不留半条路线

    def test_unscheduled_retry_after_new_train(self):
        piece = self._staged_piece()
        booking = self._book(piece, latest=100)["booking"]
        self.assertEqual(booking["status"], "UNSCHEDULED")
        # 补开车次后为同一订舱重试，保留原时限及受理顺序
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50)
        result = self.svc.retry_booking(booking["id"], op_no=self._op_no(),
                                        business_time=0)
        retried = result["booking"]
        self.assertEqual(retried["status"], "SCHEDULED")
        self.assertEqual(retried["latest_arrival"], 100)
        self.assertEqual(retried["accept_seq"], booking["accept_seq"])
        # 已排定的订舱不能重试
        with self.assertRaises(StateError) as ctx:
            self.svc.retry_booking(booking["id"], op_no=self._op_no(),
                                   business_time=0)
        self.assertEqual(ctx.exception.code, "BOOKING_NOT_PENDING")


class TestDepartureAndArrival(DispatchTestBase):
    def _booked_on(self, train_no="G1", dep=10, arr=50, capacity=2,
                   latest=100):
        piece = self._staged_piece()
        self._publish(train_no, self.car1, self.st_a, self.st_c, dep, arr,
                      capacity=capacity)
        self._book(piece, latest=latest)
        train_id = next(t.id for t in self.svc.trains.values()
                        if t.train_no == train_no)
        return piece, train_id

    def test_depart_before_published_time_rejected(self):
        piece, train_id = self._booked_on(dep=10)
        with self.assertRaises(StateError) as ctx:
            self.svc.confirm_departure(train_id, op_no=self._op_no(),
                                       business_time=9, piece_ids=[piece.id])
        self.assertEqual(ctx.exception.code, "TRAIN_NOT_DUE")

    def test_depart_marks_in_transit_and_freezes_manifest(self):
        piece, train_id = self._booked_on()
        result = self.svc.confirm_departure(
            train_id, op_no=self._op_no(), business_time=10,
            piece_ids=[piece.id])
        self.assertEqual(result["train"]["status"], "DEPARTED")
        self.assertEqual(result["train"]["manifest"], [piece.id])
        self.assertEqual(result["train"]["actual_departure"], 10)
        piece = self.svc.pieces[piece.id]
        self.assertEqual(piece.custody, Custody.ON_CAR)
        self.assertEqual(piece.on_train_id, train_id)
        view = self.svc.piece_dispatch_view(piece.id)
        self.assertEqual(view["actual_position"]["kind"], "IN_TRANSIT")
        self.assertEqual(view["waiting"]["reason"], "IN_TRANSIT")
        # 清单冻结：不能再次发车、不能改动
        with self.assertRaises(StateError):
            self.svc.confirm_departure(train_id, op_no=self._op_no(),
                                       business_time=11, piece_ids=[])
        self.assertEqual(self.svc.trains[train_id].manifest, [piece.id])

    def test_empty_manifest_allowed(self):
        _, train_id = self._booked_on()
        result = self.svc.confirm_departure(
            train_id, op_no=self._op_no(), business_time=10, piece_ids=[])
        self.assertEqual(result["train"]["manifest"], [])

    def test_manifest_must_be_booked_and_waiting(self):
        stray = self._staged_piece()  # 在站待装但未订该车次
        booked, train_id = self._booked_on()
        with self.assertRaises(ConflictError) as ctx:
            self.svc.confirm_departure(train_id, op_no=self._op_no(),
                                       business_time=10,
                                       piece_ids=[stray.id])
        self.assertEqual(ctx.exception.code, "PIECE_NOT_BOOKED_ON_TRAIN")
        # 未装件留站，车次正常发出
        self.svc.confirm_departure(train_id, op_no=self._op_no(),
                                   business_time=10, piece_ids=[booked.id])
        self.assertEqual(self.svc.pieces[stray.id].custody,
                         Custody.AT_STATION)

    def test_car_cannot_depart_twice_while_in_transit(self):
        piece, train_id = self._booked_on()
        self._publish("G2", self.car1, self.st_c, self.st_a, 60, 90)
        other = next(t.id for t in self.svc.trains.values()
                     if t.train_no == "G2")
        self.svc.confirm_departure(train_id, op_no=self._op_no(),
                                   business_time=10, piece_ids=[piece.id])
        with self.assertRaises(ConflictError) as ctx:
            self.svc.confirm_departure(other, op_no=self._op_no(),
                                       business_time=60, piece_ids=[])
        self.assertEqual(ctx.exception.code, "CAR_IN_TRANSIT")
        # 到站后同一车辆可再次发车
        self.svc.confirm_arrival(train_id, op_no=self._op_no(),
                                 business_time=60, actual_arrival=50)
        self.svc.confirm_departure(other, op_no=self._op_no(),
                                   business_time=60, piece_ids=[])

    def test_arrival_at_destination_stays_on_car_for_delivery(self):
        piece, train_id = self._booked_on()
        self.svc.confirm_departure(train_id, op_no=self._op_no(),
                                   business_time=10, piece_ids=[piece.id])
        result = self.svc.confirm_arrival(
            train_id, op_no=self._op_no(), business_time=60,
            actual_arrival=55)
        self.assertEqual(result["arrived"][0]["disposition"],
                         "ON_CAR_AT_DESTINATION")
        piece = self.svc.pieces[piece.id]
        self.assertEqual(piece.custody, Custody.ON_CAR)  # 留在车上
        self.assertEqual(self._booking_of(piece).status,
                         BookingStatus.FULFILLED)
        view = self.svc.piece_dispatch_view(piece.id)
        self.assertEqual(view["waiting"]["reason"], "AWAITING_DELIVERY")
        self.assertEqual(len(view["rides"]), 1)  # 已走车次
        self.assertEqual(view["rides"][0]["arrived_at"], 55)
        # 原交付操作确认（沿用现有载车/回执规则）
        delivered = self.svc.report_delivered(self.drv1.id, [piece.id],
                                              "RPT-D-1")
        self.assertEqual(delivered["results"][0]["status"], "DELIVERED")
        self.assertIsNone(self.svc.pieces[piece.id].active_booking_id)

    def test_delivery_before_actual_arrival_rejected(self):
        piece, train_id = self._booked_on()
        self.svc.confirm_departure(train_id, op_no=self._op_no(),
                                   business_time=10, piece_ids=[piece.id])
        # 在途不能提前交付：最终交付资格须来自实际到达
        with self.assertRaises(ConflictError) as ctx:
            self.svc.report_delivered(self.drv1.id, [piece.id], "RPT-D-1")
        self.assertEqual(ctx.exception.code, "PIECE_IN_TRANSIT")

    def test_late_actual_arrival_still_deliverable(self):
        # 实际到达晚于订舱时限，仍留车上等原交付操作确认
        piece, train_id = self._booked_on(arr=50, latest=60)
        self.svc.confirm_departure(train_id, op_no=self._op_no(),
                                   business_time=10, piece_ids=[piece.id])
        self.svc.confirm_arrival(train_id, op_no=self._op_no(),
                                 business_time=500, actual_arrival=500)
        delivered = self.svc.report_delivered(self.drv1.id, [piece.id],
                                              "RPT-D-LATE")
        self.assertEqual(delivered["results"][0]["status"], "DELIVERED")

    def test_transfer_piece_staged_with_15min_connection(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_b, 10, 50)
        self._publish("G2", self.car2, self.st_b, self.st_c, 65, 90)
        self._book(piece, latest=200)
        t1 = next(t.id for t in self.svc.trains.values()
                  if t.train_no == "G1")
        self.svc.confirm_departure(t1, op_no=self._op_no(), business_time=10,
                                   piece_ids=[piece.id])
        result = self.svc.confirm_arrival(t1, op_no=self._op_no(),
                                          business_time=50, actual_arrival=50)
        self.assertEqual(result["arrived"][0]["disposition"], "AT_STATION")
        piece = self.svc.pieces[piece.id]
        self.assertEqual(piece.custody, Custody.AT_STATION)
        self.assertEqual(piece.station_id, self.st_b.id)
        self.assertEqual(piece.station_available_at, 50)  # 65 后才能接续

    def test_late_arrival_breaks_connection_and_rebooks(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_b, 10, 50)
        self._publish("G2", self.car2, self.st_b, self.st_c, 65, 90)
        self._publish("G3", self.car3, self.st_b, self.st_c, 120, 150)
        self._book(piece, latest=300)
        t1 = next(t.id for t in self.svc.trains.values()
                  if t.train_no == "G1")
        self.svc.confirm_departure(t1, op_no=self._op_no(), business_time=10,
                                   piece_ids=[piece.id])
        # 实际到达 100：G2（65 发）接续不上，自动改签到 G3
        self.svc.confirm_arrival(t1, op_no=self._op_no(),
                                 business_time=100, actual_arrival=100)
        booking = self._booking_of(self.svc.pieces[piece.id])
        self.assertEqual(booking.status, BookingStatus.SCHEDULED)
        self.assertEqual([self.svc.trains[l.train_id].train_no
                          for l in booking.planned_legs()], ["G3"])


class TestRebooking(DispatchTestBase):
    def test_cancel_train_rebooks_in_accept_order(self):
        p1 = self._staged_piece()
        p2 = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50,
                      capacity=2)
        self._publish("G2", self.car2, self.st_a, self.st_c, 20, 60,
                      capacity=1)
        b1 = self._book(p1, latest=100)["booking"]
        b2 = self._book(p2, latest=100)["booking"]
        g1 = next(t.id for t in self.svc.trains.values()
                  if t.train_no == "G1")
        result = self.svc.cancel_train(g1, op_no=self._op_no(),
                                       business_time=0)
        # G2 只剩 1 个位置：先受理的 b1 改订成功，b2 待安排
        self.assertEqual(result["rebooking"]["rebooked_booking_ids"],
                         [b1["id"]])
        self.assertEqual(result["rebooking"]["unscheduled_booking_ids"],
                         [b2["id"]])
        rb1 = self.svc.get_booking_view(b1["id"])["booking"]
        self.assertEqual([l["train_no"] for l in rb1["remaining_legs"]],
                         ["G2"])
        rb2 = self.svc.get_booking_view(b2["id"])["booking"]
        self.assertEqual(rb2["status"], "UNSCHEDULED")
        self.assertEqual(rb2["remaining_legs"], [])  # 不留半条路线
        # 待安排件的查询可见实际位置与等待原因
        view = self.svc.piece_dispatch_view(p2.id)
        self.assertEqual(view["waiting"]["reason"], "NO_FEASIBLE_ROUTE")
        self.assertEqual(view["actual_position"]["kind"], "AT_STATION")

    def test_still_feasible_booking_keeps_original_slots(self):
        p1 = self._staged_piece()
        p2 = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50,
                      capacity=1)
        self._publish("G2", self.car2, self.st_a, self.st_c, 20, 60)
        b1 = self._book(p1, latest=100)["booking"]  # 占 G1
        b2 = self._book(p2, latest=100)["booking"]  # G1 满，占 G2
        g1 = next(t.id for t in self.svc.trains.values()
                  if t.train_no == "G1")
        # G1 改点但仍可行：两件订舱都保留原位置
        self.svc.reschedule_train(g1, op_no=self._op_no(), business_time=0,
                                  planned_departure=12, planned_arrival=55)
        self.assertEqual(self.svc.get_booking_view(b1["id"])["booking"]
                         ["remaining_legs"][0]["train_no"], "G1")
        self.assertEqual(self.svc.get_booking_view(b2["id"])["booking"]
                         ["remaining_legs"][0]["train_no"], "G2")

    def test_reschedule_breaking_deadline_rebooks(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50)
        self._publish("G2", self.car2, self.st_a, self.st_c, 20, 60)
        booking = self._book(piece, latest=55)["booking"]  # 只能走 G1
        g1 = next(t.id for t in self.svc.trains.values()
                  if t.train_no == "G1")
        # G1 改点到 70 超过时限 55 → 改签 G2（60 到达也超时）→ 待安排
        result = self.svc.reschedule_train(
            g1, op_no=self._op_no(), business_time=0,
            planned_departure=30, planned_arrival=70)
        self.assertEqual(result["rebooking"]["unscheduled_booking_ids"],
                         [booking["id"]])

    def test_business_time_advance_invalidates_route(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50)
        self._publish("G2", self.car2, self.st_a, self.st_c, 30, 70)
        booking = self._book(piece, latest=100)["booking"]
        # 营业时刻推进到 15：G1（10 发）已过时，自动改签 G2
        self._publish("G9", self.car3, self.st_b, self.st_c, 100, 120,
                      business_time=15)
        rb = self.svc.get_booking_view(booking["id"])["booking"]
        self.assertEqual([l["train_no"] for l in rb["remaining_legs"]],
                         ["G2"])

    def test_not_loaded_piece_rebooked_from_actual_station(self):
        p1 = self._staged_piece()
        p2 = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50,
                      capacity=2)
        self._publish("G2", self.car2, self.st_a, self.st_c, 30, 70)
        self._book(p1, latest=100)
        b2 = self._book(p2, latest=100)["booking"]
        g1 = next(t.id for t in self.svc.trains.values()
                  if t.train_no == "G1")
        # 只装走 p1；p2 未装留站，原占位失效 → 自动改签 G2
        result = self.svc.confirm_departure(
            g1, op_no=self._op_no(), business_time=10, piece_ids=[p1.id])
        self.assertEqual(result["rebooking"]["rebooked_booking_ids"],
                         [b2["id"]])
        self.assertEqual(self.svc.pieces[p2.id].custody, Custody.AT_STATION)
        rb = self.svc.get_booking_view(b2["id"])["booking"]
        self.assertEqual([l["train_no"] for l in rb["remaining_legs"]],
                         ["G2"])

    def test_in_transit_replan_uses_later_of_eta_and_business_time(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_b, 10, 50)
        self._publish("G2", self.car2, self.st_b, self.st_c, 65, 90)
        self._publish("G3", self.car3, self.st_b, self.st_c, 220, 250)
        booking = self._book(piece, latest=300)["booking"]
        t1 = next(t.id for t in self.svc.trains.values()
                  if t.train_no == "G1")
        self.svc.confirm_departure(t1, op_no=self._op_no(), business_time=10,
                                   piece_ids=[piece.id])
        # 营业时刻推进到 200（G1 仍在途，预计 50 到）：
        # 接续按 max(50, 200)+15=215 计算，G2（65 发）失效 → 改签 G3（220 发）
        self.svc.publish_train(op_no=self._op_no(), business_time=200,
                               train_no="G8", car_id=self.car3.id,
                               origin_station_id=self.st_b.id,
                               dest_station_id=self.st_c.id,
                               planned_departure=400, planned_arrival=410,
                               capacity=1)
        rb = self.svc.get_booking_view(booking["id"])["booking"]
        planned = [l["train_no"] for l in rb["remaining_legs"]
                   if l["status"] == "PLANNED"]
        self.assertEqual(planned, ["G3"])
        # 在途段保持 BOARDED，不动
        legs = {l["train_no"]: l["status"] for l in rb["legs"]}
        self.assertEqual(legs["G1"], "BOARDED")

    def test_no_partial_route_left_when_rebooking_fails(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_b, 10, 50)
        self._publish("G2", self.car2, self.st_b, self.st_c, 65, 90)
        booking = self._book(piece, latest=300)["booking"]
        g2 = next(t.id for t in self.svc.trains.values()
                  if t.train_no == "G2")
        # 取消第二段且无替代：整条约程释放，G1 的占位也不留
        self.svc.cancel_train(g2, op_no=self._op_no(), business_time=0)
        rb = self.svc.get_booking_view(booking["id"])["booking"]
        self.assertEqual(rb["status"], "UNSCHEDULED")
        self.assertEqual(rb["remaining_legs"], [])
        occupancy = {t["train_no"]: t["remaining"]
                     for t in self.svc.list_trains()["trains"]}
        self.assertEqual(occupancy["G1"], 2)  # 占位已释放


class TestDispatchIdempotency(DispatchTestBase):
    def test_same_op_same_content_replays(self):
        piece = self._staged_piece()
        body = dict(op_no="OP-1", business_time=0, train_no="G1",
                    car_id=self.car1.id, origin_station_id=self.st_a.id,
                    dest_station_id=self.st_c.id, planned_departure=10,
                    planned_arrival=50, capacity=2)
        r1 = self.svc.publish_train(**body)
        r2 = self.svc.publish_train(**body)
        self.assertTrue(r2["replayed"])
        self.assertEqual(r1["train"]["id"], r2["train"]["id"])
        self.assertEqual(len(self.svc.trains), 1)  # 不重复建车次

    def test_same_op_different_content_conflicts(self):
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50,
                      op_no="OP-1")
        with self.assertRaises(ConflictError) as ctx:
            self._publish("G2", self.car1, self.st_a, self.st_c, 10, 50,
                          op_no="OP-1")
        self.assertEqual(ctx.exception.code, "DISPATCH_OP_CONFLICT")

    def test_failed_op_leaves_no_record(self):
        # 无效操作不占用操作编号，也不留部分状态
        with self.assertRaises(ValidationError):
            self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50,
                          capacity=0, op_no="OP-1")
        result = self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50,
                               op_no="OP-1")
        self.assertNotIn("replayed", result)
        self.assertEqual(len(self.svc.trains), 1)
        self.assertEqual(self.svc.dispatch_status()["business_time"], 0)

    def test_depart_replay_does_not_double_board(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50)
        self._book(piece, latest=100)
        train_id = next(iter(self.svc.trains))
        r1 = self.svc.confirm_departure(train_id, op_no="OP-D",
                                        business_time=10,
                                        piece_ids=[piece.id])
        r2 = self.svc.confirm_departure(train_id, op_no="OP-D",
                                        business_time=10,
                                        piece_ids=[piece.id])
        self.assertTrue(r2["replayed"])
        self.assertEqual(r1["train"]["manifest"], r2["train"]["manifest"])
        self.assertEqual(len(self.svc.pieces[piece.id].train_rides), 0)

    def test_replay_after_clock_advanced_returns_original(self):
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50,
                      business_time=0, op_no="OP-1")
        self._publish("G2", self.car2, self.st_a, self.st_c, 20, 60,
                      business_time=5, op_no="OP-2")
        # 营业时刻已推进到 5，重放旧操作（business_time=0）仍返回原结果
        replay = self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50,
                               business_time=0, op_no="OP-1")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["business_time"], 0)  # 首次受理时的营业时刻


class TestHandoverIntegration(DispatchTestBase):
    def test_booked_piece_cannot_move_via_handover_doc(self):
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50)
        self._book(piece, latest=100)
        with self.assertRaises(ConflictError) as ctx:
            self.svc.create_handover_doc(self.st_a.id, self.car2.id,
                                         [piece.id])
        self.assertEqual(ctx.exception.code, "PIECE_IN_BOOKING")

    def test_accepted_old_report_still_replays(self):
        piece = self._new_piece()
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [piece.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(doc.id, self.drv1.id, [piece.id], "RPT-OLD")
        self.svc.cancel_doc(doc.id)
        # 订舱后，已受理的旧报告可照常重送（幂等回放）
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50)
        self._book(piece, latest=100)
        replay = self.svc.report_unloaded(doc.id, self.drv1.id, [piece.id],
                                          "RPT-OLD")
        self.assertTrue(replay["replayed"])

    def test_unbooked_pieces_follow_normal_flow(self):
        piece = self._new_piece()
        self._publish("G1", self.car3, self.st_a, self.st_c, 10, 50)
        doc = self.svc.create_handover_doc(
            self.st_a.id, self.car2.id, [piece.id], from_car_id=self.car1.id)
        self.svc.report_unloaded(doc.id, self.drv1.id, [piece.id], "RPT-U")
        self.svc.report_loaded(doc.id, self.drv2.id, [piece.id], "RPT-L")
        result = self.svc.report_delivered(self.drv2.id, [piece.id], "RPT-D")
        self.assertEqual(result["results"][0]["status"], "DELIVERED")

    def test_delivery_of_booked_piece_charges_freight_as_usual(self):
        carrier = self.svc.register_carrier("CARR-1", "顺达承运")
        self.svc.assign_car_carrier(self.car1.id, carrier.id)
        piece = self._staged_piece()
        self.svc.register_freight(piece.id, 12000)
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50)
        self._book(piece, latest=100)
        train_id = next(iter(self.svc.trains))
        self.svc.confirm_departure(train_id, op_no=self._op_no(),
                                   business_time=10, piece_ids=[piece.id])
        self.svc.confirm_arrival(train_id, op_no=self._op_no(),
                                 business_time=50, actual_arrival=50)
        result = self.svc.report_delivered(self.drv1.id, [piece.id], "RPT-D")
        self.assertEqual(result["results"][0]["payable"]["agreed_amount"],
                         12000)
        self.assertEqual(self.svc.piece_payable(piece.id)["unpaid"], 12000)


class TestDispatchPersistence(DispatchTestBase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "state.json")
        super().setUp()

    def _new_service(self) -> HandoverService:
        return HandoverService(store=JsonFileStore(self.path))

    def test_dispatch_state_survives_restart(self):
        self.svc = self._new_service()
        self.st_a = self.svc.register_station("STA")
        self.st_b = self.svc.register_station("STB")
        self.st_c = self.svc.register_station("STC")
        self.car1 = self.svc.register_car("C001")
        self.car2 = self.svc.register_car("C002")
        self.car3 = self.svc.register_car("C003")
        self.drv1 = self.svc.register_driver("赵司机", self.car1.id)
        self.drv2 = self.svc.register_driver("钱司机", self.car2.id)
        self.drv3 = self.svc.register_driver("孙司机", self.car3.id)
        self.wb = self.svc.register_waybill("WB-1", self.st_a.id, self.st_c.id)
        piece = self._staged_piece()
        self._publish("G1", self.car1, self.st_a, self.st_c, 10, 50,
                      business_time=0, op_no="OP-1")
        self._book(piece, latest=100, op_no="OP-2")
        train_id = next(iter(self.svc.trains))
        self.svc.confirm_departure(train_id, op_no="OP-3", business_time=10,
                                   piece_ids=[piece.id])

        # 模拟重启：调度与货运状态完整恢复，可继续办理
        svc2 = self._new_service()
        self.assertEqual(svc2.dispatch_status()["business_time"], 10)
        train = svc2.get_train_view(train_id)["train"]
        self.assertEqual(train["status"], "DEPARTED")
        self.assertEqual(train["manifest"], [piece.id])
        # 操作编号幂等记录在恢复后仍生效
        replay = svc2.confirm_departure(train_id, op_no="OP-3",
                                        business_time=10,
                                        piece_ids=[piece.id])
        self.assertTrue(replay["replayed"])
        # 继续调度：到站 → 交付
        svc2.confirm_arrival(train_id, op_no="OP-4", business_time=50,
                             actual_arrival=50)
        result = svc2.report_delivered(self.drv1.id, [piece.id], "RPT-D")
        self.assertEqual(result["results"][0]["status"], "DELIVERED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
