"""编组交接核心服务。

责任链规则（需求逐条落地）：

1. 一张运单可跨多辆车，但最终交付按**原始货件身份**（piece id + 封签号）判定。
2. 换挂以交接单为单位，逐件两阶段推进：旧车卸下（ON_CAR → AT_STATION），
   新车装入（AT_STATION → ON_CAR）。已卸未装的件任何列车都不能报到。
3. 原车已交付（DELIVERED 终态）的件不能再换挂；换挂/卸车/装车报告遇到它一律冲突。
4. 交接单允许部分完成；取消时未卸件仍归旧车，已卸件留站端，
   **绝不回写**为旧车仍载。站端发起的装车单取消时，未装件留站端。
5. 补传按 report_id 幂等：先被服务接受的有效事实为准，重复补传返回同一结果；
   持旧交接单报告“未被移走”的件仍受理，报告“已移走”的件返回责任链冲突。
6. 最终交付确认后不可由换挂冲销（DELIVERED 为终态，任何转移都被拒绝）。
"""

from __future__ import annotations

import functools
import json
import threading
from typing import Any, Callable, Optional

from .dispatch import (
    TRANSFER_MINUTES,
    Booking,
    BookingLeg,
    BookingStatus,
    LegStatus,
    Train,
    TrainStatus,
    find_route,
)
from .errors import (
    ConflictError,
    NotFoundError,
    StateError,
    ValidationError,
)
from .finance import FinanceLedger, require_positive_cents
from .models import (
    Car,
    Custody,
    CustodyEvent,
    DocStatus,
    Driver,
    EventType,
    HandoverDoc,
    HandoverItem,
    Piece,
    PlanStatus,
    Station,
    Waybill,
    new_id,
    now_ts,
)
from .persistence import JsonFileStore
from .pickup import PickupLedger
from .receipts import MockReceiptGateway


def _persisted(fn: Callable) -> Callable:
    """写操作装饰器：在同一把锁内执行并在成功后落盘快照。

    异常时不持久化（状态未提交）；快照在锁内序列化，保证多线程下一致。
    """

    @functools.wraps(fn)
    def wrapper(self: "HandoverService", *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            result = fn(self, *args, **kwargs)
            self._persist()
            return result

    return wrapper


class HandoverService:
    """线程安全的实现；所有公开方法都在同一把重入锁内执行。

    默认内存运行；传入 ``store``（如 :class:`JsonFileStore`）后，
    每次成功写操作都会落盘快照，进程重启后自动恢复全部货运与结算状态。
    """

    def __init__(self, clock: Callable[[], float] = now_ts,
                 store: Optional[JsonFileStore] = None,
                 currency: str = "CNY") -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._store = store
        self.cars: dict[str, Car] = {}
        self.drivers: dict[str, Driver] = {}
        self.stations: dict[str, Station] = {}
        self.waybills: dict[str, Waybill] = {}
        self.pieces: dict[str, Piece] = {}
        self.docs: dict[str, HandoverDoc] = {}
        self.events: list[CustodyEvent] = []
        # report_id -> 首次受理时的响应（离线补传幂等的事实依据）
        self._accepted_reports: dict[str, dict[str, Any]] = {}
        # ---- 调度订舱 ----
        self.trains: dict[str, Train] = {}
        self.bookings: dict[str, Booking] = {}
        self._booking_seq = 0          # 订舱受理顺序
        self._business_time = 0        # 当前营业时刻（整数分钟，单调不减）
        # op_no -> {"content": 规范化内容, "response": 首次结果}（调度写入幂等）
        self._dispatch_ops: dict[str, dict[str, Any]] = {}
        self.receipts = MockReceiptGateway()
        # 货运财务台账（承运方/应付/调减/结算批次/模拟打款端）
        self.finance = FinanceLedger(clock=self._clock, currency=currency)
        # 目的站提货台账（启用/授权链/备货单/提货凭证）
        self.pickup = PickupLedger(
            self.pieces, self.waybills, self.stations, clock=self._clock)
        self.pickup.event_hook = self._pickup_event_hook
        self.pickup.receipt_hook = self._pickup_receipt_hook
        if self._store is not None:
            snapshot = self._store.load()
            if snapshot is not None:
                self._restore(snapshot)

    # ------------------------------------------------------------------ helpers

    def _time(self) -> float:
        return self._clock()

    def _record(self, event_type: EventType, piece_id: str, **kw: Any) -> CustodyEvent:
        event = CustodyEvent(
            id=new_id("evt"),
            event_type=event_type,
            piece_id=piece_id,
            at=self._time(),
            **kw,
        )
        self.events.append(event)
        return event

    def _pickup_event_hook(self, event_type: str, piece_id: str,
                           detail: dict[str, Any]) -> None:
        """提货台账事件桥接到统一责任链事件流。"""
        try:
            etype = EventType(event_type)
        except ValueError:
            etype = None
        if etype is not None:
            self._record(etype, piece_id, detail=detail)

    def _pickup_receipt_hook(self, kind: str, reference: str,
                             payload: dict[str, Any]):
        """提货凭证通过模拟回执网关编号并留档。"""
        return self.receipts.issue(kind, reference, payload)

    def _get(self, store: dict, key: str, kind: str) -> Any:
        obj = store.get(key)
        if obj is None:
            raise NotFoundError(f"{kind} 不存在: {key}", code=f"{kind.upper()}_NOT_FOUND")
        return obj

    def _get_piece(self, piece_id: str) -> Piece:
        return self._get(self.pieces, piece_id, "piece")

    def _get_doc(self, doc_id: str) -> HandoverDoc:
        return self._get(self.docs, doc_id, "handover_doc")

    def _require_open_doc(self, doc_id: str) -> HandoverDoc:
        doc = self._get_doc(doc_id)
        if doc.status is not DocStatus.OPEN:
            raise StateError(
                f"交接单 {doc.doc_no} 已{doc.status.value}，不能再报告作业",
                code="DOC_NOT_OPEN",
                details={"doc_id": doc.id, "status": doc.status.value},
            )
        return doc

    def _require_driver(self, driver_id: str) -> Driver:
        driver = self.drivers.get(driver_id)
        if driver is None:
            raise NotFoundError(f"司机不存在: {driver_id}", code="DRIVER_NOT_FOUND")
        return driver

    def _check_report_id(self, report_id: Optional[str]) -> None:
        if not report_id or not isinstance(report_id, str) or not report_id.strip():
            raise ValidationError("report_id 必填，用于离线补传幂等识别")

    def _replay_if_seen(self, report_id: str) -> Optional[dict[str, Any]]:
        """补传命中：返回首次受理的事实响应。"""
        seen = self._accepted_reports.get(report_id)
        if seen is not None:
            return {"replayed": True, **seen}
        return None

    def _store_report(self, report_id: str, response: dict[str, Any]) -> None:
        self._accepted_reports[report_id] = response

    # ------------------------------------------------------------ 持久化

    def _persist(self) -> None:
        """把完整状态落盘（仅配置了 store 时）。调用方须持有锁。"""
        if self._store is None:
            return
        self._store.save(self._snapshot())

    def _snapshot(self) -> dict[str, Any]:
        return {
            "version": 1,
            "cars": [c.to_dict() for c in self.cars.values()],
            "drivers": [d.to_dict() for d in self.drivers.values()],
            "stations": [s.to_dict() for s in self.stations.values()],
            "waybills": [w.to_dict() for w in self.waybills.values()],
            "pieces": [p.to_dict() for p in self.pieces.values()],
            "docs": [d.to_dict() for d in self.docs.values()],
            "events": [e.to_dict() for e in self.events],
            "accepted_reports": self._accepted_reports,
            "business_time": self._business_time,
            "booking_seq": self._booking_seq,
            "trains": [t.to_dict() for t in self.trains.values()],
            "bookings": [b.to_dict() for b in self.bookings.values()],
            "dispatch_ops": self._dispatch_ops,
            "receipts": self.receipts.snapshot(),
            "finance": self.finance.snapshot(),
            "pickup": self.pickup.snapshot(),
        }

    def _restore(self, data: dict[str, Any]) -> None:
        self.cars = {c["id"]: Car.from_dict(c) for c in data.get("cars", [])}
        self.drivers = {d["id"]: Driver.from_dict(d)
                        for d in data.get("drivers", [])}
        self.stations = {s["id"]: Station.from_dict(s)
                         for s in data.get("stations", [])}
        self.waybills = {w["id"]: Waybill.from_dict(w)
                         for w in data.get("waybills", [])}
        self.pieces = {p["id"]: Piece.from_dict(p)
                       for p in data.get("pieces", [])}
        self.docs = {d["id"]: HandoverDoc.from_dict(d)
                     for d in data.get("docs", [])}
        self.events = [CustodyEvent.from_dict(e) for e in data.get("events", [])]
        self._accepted_reports = dict(data.get("accepted_reports", {}))
        self._business_time = data.get("business_time", 0)
        self._booking_seq = data.get("booking_seq", 0)
        self.trains = {t["id"]: Train.from_dict(t)
                       for t in data.get("trains", [])}
        self.bookings = {b["id"]: Booking.from_dict(b)
                         for b in data.get("bookings", [])}
        self._dispatch_ops = dict(data.get("dispatch_ops", {}))
        self.receipts.restore(data.get("receipts", {}))
        self.finance.restore(data.get("finance", {}))
        # 提货台账与 pieces/waybills/stations 必须共享同一批对象；
        # 上面的恢复重建了字典，这里重新绑定引用，并恢复注入时钟，
        # 否则台账会停留在构造时的空字典上、或回落到系统时钟误判到期
        self.pickup._pieces = self.pieces
        self.pickup._waybills = self.waybills
        self.pickup._station_store = self.stations
        self.pickup._clock = self._clock
        if "pickup" in data:
            self.pickup.restore(data["pickup"])

    # ------------------------------------------------------------ 主数据登记

    @_persisted
    def register_car(self, code: str, car_id: Optional[str] = None) -> Car:
        with self._lock:
            car_id = car_id or new_id("car")
            if any(c.code == code for c in self.cars.values()):
                raise ValidationError(f"车号已存在: {code}", code="CAR_CODE_DUPLICATE")
            car = Car(id=car_id, code=code)
            self.cars[car.id] = car
            return car

    @_persisted
    def register_station(self, code: str, station_id: Optional[str] = None) -> Station:
        with self._lock:
            station_id = station_id or new_id("st")
            if any(s.code == code for s in self.stations.values()):
                raise ValidationError(f"站码已存在: {code}", code="STATION_CODE_DUPLICATE")
            station = Station(id=station_id, code=code)
            self.stations[station.id] = station
            return station

    @_persisted
    def register_driver(self, name: str, car_id: Optional[str] = None,
                        driver_id: Optional[str] = None) -> Driver:
        with self._lock:
            driver_id = driver_id or new_id("drv")
            if car_id is not None and car_id not in self.cars:
                raise NotFoundError(f"车辆不存在: {car_id}", code="CAR_NOT_FOUND")
            driver = Driver(id=driver_id, name=name, car_id=car_id)
            self.drivers[driver.id] = driver
            return driver

    def assign_driver_car(self, driver_id: str, car_id: Optional[str]) -> Driver:
        with self._lock:
            driver = self._require_driver(driver_id)
            if car_id is not None and car_id not in self.cars:
                raise NotFoundError(f"车辆不存在: {car_id}", code="CAR_NOT_FOUND")
            driver.car_id = car_id
            return driver

    @_persisted
    def register_waybill(self, code: str, origin_station_id: str,
                         destination_station_id: str,
                         waybill_id: Optional[str] = None,
                         forwarder_id: Optional[str] = None) -> Waybill:
        with self._lock:
            waybill_id = waybill_id or new_id("wb")
            self._get(self.stations, origin_station_id, "station")
            self._get(self.stations, destination_station_id, "station")
            if forwarder_id is not None:
                self.pickup.require_forwarder(forwarder_id)
            if any(w.code == code for w in self.waybills.values()):
                raise ValidationError(f"运单号已存在: {code}", code="WAYBILL_CODE_DUPLICATE")
            waybill = Waybill(
                id=waybill_id, code=code,
                origin_station_id=origin_station_id,
                destination_station_id=destination_station_id,
                forwarder_id=forwarder_id,
            )
            self.waybills[waybill.id] = waybill
            return waybill

    @_persisted
    def register_piece(self, waybill_id: str, seal_no: str, car_id: str,
                       piece_id: Optional[str] = None) -> Piece:
        """登记带封签货件，初始在始发车上。"""
        with self._lock:
            waybill = self._get(self.waybills, waybill_id, "waybill")
            self._get(self.cars, car_id, "car")
            if waybill.pickup_enabled:
                # 启用站端提货时已一次性登记全部货件的初始收货人，不能再补登记
                raise StateError(
                    f"运单 {waybill.code} 已启用站端提货，不能再补登记货件",
                    code="PICKUP_ALREADY_ENABLED",
                    details={"waybill_id": waybill_id})
            if any(p.seal_no == seal_no and p.waybill_id == waybill_id
                   for p in self.pieces.values()):
                raise ValidationError(
                    f"运单 {waybill.code} 下封签号已存在: {seal_no}",
                    code="SEAL_DUPLICATE",
                )
            piece_id = piece_id or new_id("pc")
            piece = Piece(
                id=piece_id, waybill_id=waybill_id, seal_no=seal_no,
                custody=Custody.ON_CAR, car_id=car_id,
            )
            self.pieces[piece.id] = piece
            waybill.piece_ids.append(piece.id)
            self._record(
                EventType.PIECE_REGISTERED, piece.id,
                car_id=car_id, station_id=waybill.origin_station_id,
                detail={"seal_no": seal_no, "waybill_id": waybill_id},
            )
            return piece

    # ------------------------------------------------------------ 交接单管理

    @_persisted
    def create_handover_doc(self, station_id: str, to_car_id: str, piece_ids: list[str],
                            from_car_id: Optional[str] = None,
                            doc_no: Optional[str] = None) -> HandoverDoc:
        """创建交接单。

        * ``from_car_id`` 非空：旧车换挂，货件必须在该旧车上；
        * ``from_car_id`` 为空：站端装车单，货件必须已在该站待装。
        已交付件、已挂在其它未完结单据上的件不得纳入。
        """
        with self._lock:
            station = self._get(self.stations, station_id, "station")
            self._get(self.cars, to_car_id, "car")
            if from_car_id is not None:
                self._get(self.cars, from_car_id, "car")
            if not piece_ids:
                raise ValidationError("交接单至少包含一个货件")
            if len(set(piece_ids)) != len(piece_ids):
                raise ValidationError("交接单内货件重复")
            doc_no = doc_no or f"HD-{new_id('')[4:].upper()}"
            if any(d.doc_no == doc_no for d in self.docs.values()):
                raise ValidationError(f"交接单号已存在: {doc_no}", code="DOC_NO_DUPLICATE")

            doc = HandoverDoc(
                id=new_id("doc"), doc_no=doc_no, station_id=station.id,
                from_car_id=from_car_id, to_car_id=to_car_id,
            )
            # 校验阶段：全部通过后才占用货件，保证建单原子性
            for pid in piece_ids:
                piece = self._get_piece(pid)
                if piece.active_doc_id is not None:
                    raise ConflictError(
                        f"货件 {piece.id} 已挂在未完结交接单 {piece.active_doc_id} 上",
                        code="PIECE_ALREADY_PLANNED",
                        details={"piece_id": piece.id, "active_doc_id": piece.active_doc_id},
                    )
                if piece.active_booking_id is not None:
                    # 订舱办理中的货件不能用普通交接单移动
                    raise ConflictError(
                        f"货件 {piece.id} 订舱办理中（{piece.active_booking_id}），"
                        f"不能用交接单移至其他车站",
                        code="PIECE_IN_BOOKING",
                        details={"piece_id": piece.id,
                                 "booking_id": piece.active_booking_id},
                    )
                if piece.custody in (Custody.DELIVERED, Custody.AWAITING_PICKUP,
                                     Custody.PICKED_UP):
                    # 已完成承运交付的件（含待领/已提货）不能换挂
                    raise ConflictError(
                        f"货件 {piece.id} 已完成最终交付，不能换挂",
                        code="PIECE_ALREADY_DELIVERED",
                        details={"piece_id": piece.id},
                    )
                if from_car_id is not None:
                    if piece.custody is not Custody.ON_CAR or piece.car_id != from_car_id:
                        raise ConflictError(
                            f"货件 {piece.id} 不在旧车 {from_car_id} 上，无法换挂",
                            code="PIECE_NOT_ON_FROM_CAR",
                            details={
                                "piece_id": piece.id,
                                "custody": piece.custody.value,
                                "car_id": piece.car_id,
                            },
                        )
                else:
                    if piece.custody is not Custody.AT_STATION \
                            or piece.station_id != station_id:
                        raise ConflictError(
                            f"货件 {piece.id} 不在站 {station.code} 待装",
                            code="PIECE_NOT_AT_STATION",
                            details={"piece_id": piece.id},
                        )

            # 提交阶段
            for pid in piece_ids:
                piece = self._get_piece(pid)
                doc.items[pid] = HandoverItem(piece_id=pid)
                piece.active_doc_id = doc.id
                self._record(
                    EventType.DOC_CREATED, pid, doc_id=doc.id,
                    station_id=station_id,
                    from_car_id=from_car_id, to_car_id=to_car_id,
                )
            self.docs[doc.id] = doc
            return doc

    @_persisted
    def pickup_doc(self, doc_id: str, driver_id: str) -> HandoverDoc:
        """司机从站端领取交接单。"""
        with self._lock:
            doc = self._require_open_doc(doc_id)
            driver = self._require_driver(driver_id)
            doc.issued_to_driver_id = driver.id
            doc.pickup_at = self._time()
            return doc

    # ------------------------------------------------------------ 作业报告（补传幂等）
    #
    # 三个批量报告都遵循两阶段：
    #   1) 校验阶段只读取当前责任链，产出逐件变更计划（plan），任何一件冲突即抛错，
    #      此时尚未修改任何状态/回执/事件，保证批量原子性；
    #   2) 提交阶段统一落库、签发模拟回执并追加责任事件。

    @_persisted
    def report_unloaded(self, doc_id: str, driver_id: str, piece_ids: list[str],
                        report_id: str) -> dict[str, Any]:
        """旧车报告货件实际卸下到站端。批量原子，逐件幂等。"""
        with self._lock:
            self._check_report_id(report_id)
            replay = self._replay_if_seen(report_id)
            if replay is not None:
                return replay
            doc = self._require_open_doc(doc_id)
            driver = self._require_driver(driver_id)
            if not doc.is_car_sourced:
                raise StateError("站端装车单没有卸车阶段", code="NO_UNLOAD_PHASE")
            self._assert_driver_on_car(driver, doc.from_car_id)
            self._validate_batch(doc, piece_ids)

            # ---- 校验阶段：决定每件是“事实变更”还是“逐件幂等” ----
            plan: list[tuple[str, str, Any]] = []  # (piece_id, kind, payload)
            for pid in piece_ids:
                item = doc.items[pid]
                piece = self._get_piece(pid)
                if item.status is PlanStatus.LOADED:
                    raise ConflictError(
                        f"货件 {pid} 已装入新车，不能再报卸车",
                        code="PIECE_ALREADY_LOADED",
                        details={"piece_id": pid},
                    )
                if item.status is PlanStatus.UNLOADED:
                    plan.append(("idempotent", pid,
                                 self._idempotent_line(piece, "unload",
                                                       item.unload_report_id)))
                    continue
                if piece.custody is Custody.DELIVERED:
                    raise ConflictError(
                        f"货件 {pid} 已交付，不能卸车换挂",
                        code="PIECE_ALREADY_DELIVERED",
                        details={"piece_id": pid},
                    )
                if piece.custody is not Custody.ON_CAR or piece.car_id != doc.from_car_id:
                    # 已被移走（已卸/已装到别车）→ 责任链冲突
                    raise ConflictError(
                        f"货件 {pid} 已不在旧车 {doc.from_car_id} 上，卸车报告与责任链冲突",
                        code="PIECE_MOVED",
                        details={
                            "piece_id": pid,
                            "custody": piece.custody.value,
                            "car_id": piece.car_id,
                            "station_id": piece.station_id,
                        },
                    )
                plan.append(("change", pid, None))

            # ---- 提交阶段 ----
            results: list[dict[str, Any]] = []
            for kind, pid, idem in plan:
                if kind == "idempotent":
                    results.append(idem)
                    continue
                piece = self._get_piece(pid)
                item = doc.items[pid]
                piece.custody = Custody.AT_STATION
                piece.car_id = None
                piece.station_id = doc.station_id
                item.status = PlanStatus.UNLOADED
                item.unloaded_at = self._time()
                item.unload_report_id = report_id
                receipt = self.receipts.issue(
                    "UNLOAD", pid, {"doc_id": doc.id, "report_id": report_id})
                self._record(
                    EventType.UNLOADED, pid, doc_id=doc.id, report_id=report_id,
                    driver_id=driver.id, station_id=doc.station_id,
                    from_car_id=doc.from_car_id,
                    detail={"receipt_no": receipt.receipt_no},
                )
                results.append({"piece_id": pid, "status": PlanStatus.UNLOADED.value,
                                "receipt": receipt.to_dict()})
            response = {"doc_id": doc.id, "report_id": report_id,
                        "action": "unload", "results": results}
            self._store_report(report_id, response)
            self._maybe_complete(doc)
            return response

    @_persisted
    def report_loaded(self, doc_id: str, driver_id: str, piece_ids: list[str],
                      report_id: str) -> dict[str, Any]:
        """新车司机确认货件装入。批量原子，逐件幂等。"""
        with self._lock:
            self._check_report_id(report_id)
            replay = self._replay_if_seen(report_id)
            if replay is not None:
                return replay
            doc = self._require_open_doc(doc_id)
            driver = self._require_driver(driver_id)
            self._assert_driver_on_car(driver, doc.to_car_id)
            self._validate_batch(doc, piece_ids)

            plan: list[tuple[str, str, Any]] = []
            for pid in piece_ids:
                item = doc.items[pid]
                piece = self._get_piece(pid)
                if item.status is PlanStatus.LOADED:
                    plan.append(("idempotent", pid,
                                 self._idempotent_line(piece, "load",
                                                       item.load_report_id)))
                    continue
                if piece.custody is Custody.DELIVERED:
                    raise ConflictError(
                        f"货件 {pid} 已交付，不能装车",
                        code="PIECE_ALREADY_DELIVERED",
                        details={"piece_id": pid},
                    )
                if piece.custody is not Custody.AT_STATION \
                        or piece.station_id != doc.station_id:
                    # 已卸到中转站但没确认上新车的件，不能被任何列车报到；
                    # 已被其它车装走同样在此拦截
                    raise ConflictError(
                        f"货件 {pid} 当前不在站 {doc.station_id} 待装，装车报告与责任链冲突",
                        code="PIECE_NOT_AT_STATION",
                        details={
                            "piece_id": pid,
                            "custody": piece.custody.value,
                            "car_id": piece.car_id,
                            "station_id": piece.station_id,
                        },
                    )
                plan.append(("change", pid, None))

            results: list[dict[str, Any]] = []
            for kind, pid, idem in plan:
                if kind == "idempotent":
                    results.append(idem)
                    continue
                piece = self._get_piece(pid)
                item = doc.items[pid]
                piece.custody = Custody.ON_CAR
                piece.station_id = None
                piece.car_id = doc.to_car_id
                item.status = PlanStatus.LOADED
                item.loaded_at = self._time()
                item.load_report_id = report_id
                receipt = self.receipts.issue(
                    "LOAD", pid, {"doc_id": doc.id, "report_id": report_id})
                self._record(
                    EventType.LOADED, pid, doc_id=doc.id, report_id=report_id,
                    driver_id=driver.id, station_id=doc.station_id,
                    car_id=doc.to_car_id,
                    detail={"receipt_no": receipt.receipt_no},
                )
                results.append({"piece_id": pid, "status": PlanStatus.LOADED.value,
                                "receipt": receipt.to_dict()})
            response = {"doc_id": doc.id, "report_id": report_id,
                        "action": "load", "results": results}
            self._store_report(report_id, response)
            self._maybe_complete(doc)
            return response

    @_persisted
    def report_delivered(self, driver_id: str, piece_ids: list[str],
                         report_id: str, station_id: Optional[str] = None) -> dict[str, Any]:
        """司机报告货件已到目的站并完成最终交付。交付为终态，不可冲销。"""
        with self._lock:
            self._check_report_id(report_id)
            replay = self._replay_if_seen(report_id)
            if replay is not None:
                return replay
            driver = self._require_driver(driver_id)
            if not piece_ids:
                raise ValidationError("piece_ids 不能为空")
            if len(set(piece_ids)) != len(piece_ids):
                raise ValidationError("piece_ids 重复")
            if driver.car_id is None:
                raise StateError("司机当前没有值乘车辆", code="DRIVER_NO_CAR")

            # ---- 校验阶段 ----
            plan: list[tuple[str, str, Any]] = []
            for pid in piece_ids:
                piece = self._get_piece(pid)
                if piece.custody is Custody.DELIVERED \
                        or piece.custody is Custody.PICKED_UP \
                        or piece.custody is Custody.AWAITING_PICKUP:
                    # 终态/待领件的交付补传：同车幂等受理；其它报告方一律冲突
                    if piece.car_id == driver.car_id:
                        plan.append(("idempotent", pid,
                                     self._idempotent_line(piece, "deliver", None)))
                        continue
                    raise ConflictError(
                        f"货件 {pid} 已完成最终交付，不能重复交付或换挂冲销",
                        code="PIECE_ALREADY_DELIVERED",
                        details={"piece_id": pid,
                                 "delivered_station_id": piece.delivered_station_id},
                    )
                if piece.custody is not Custody.ON_CAR or piece.car_id != driver.car_id:
                    # 在站待装/已被别的车装走 → 责任链冲突，任何列车都不能报到
                    raise ConflictError(
                        f"货件 {pid} 不在司机车辆 {driver.car_id} 上，交付报告与责任链冲突",
                        code="PIECE_NOT_ON_DRIVER_CAR",
                        details={
                            "piece_id": pid,
                            "custody": piece.custody.value,
                            "car_id": piece.car_id,
                            "station_id": piece.station_id,
                        },
                    )
                if piece.on_train_id is not None:
                    # 订舱货件的最终交付资格须来自实际到达：
                    # 随车车次未确认到站前不能提前交付
                    train = self.trains.get(piece.on_train_id)
                    if train is not None and train.status is not TrainStatus.ARRIVED:
                        raise ConflictError(
                            f"货件 {pid} 随车车次 {train.train_no} 尚未确认到站，"
                            f"最终交付须以实际到达为准",
                            code="PIECE_IN_TRANSIT",
                            details={"piece_id": pid, "train_id": train.id,
                                     "train_no": train.train_no,
                                     "train_status": train.status.value},
                        )
                waybill = self._get(self.waybills, piece.waybill_id, "waybill")
                if station_id is not None and station_id != waybill.destination_station_id:
                    raise ValidationError(
                        f"货件 {pid} 的目的站不是 {station_id}",
                        code="WRONG_DESTINATION",
                        details={"piece_id": pid,
                                 "destination_station_id": waybill.destination_station_id},
                    )
                if piece.agreed_freight is not None:
                    # 有约定运费的货件按交付时实际载车登记的承运方计费；
                    # 载车未登记承运方则拒绝该次交付（整批原子回滚）
                    car = self.cars.get(driver.car_id)
                    if car is None or car.carrier_id is None:
                        raise StateError(
                            f"货件 {pid} 已登记约定运费，但载车 {driver.car_id} "
                            f"未登记承运方，拒绝本次交付",
                            code="CAR_NO_CARRIER",
                            details={"piece_id": pid, "car_id": driver.car_id},
                        )
                    self.finance.require_carrier(car.carrier_id)
                plan.append(("change", pid, waybill.destination_station_id))

            # ---- 提交阶段 ----
            results: list[dict[str, Any]] = []
            charge_pids: list[str] = []  # 本次实际交付且需计费的件
            for kind, pid, payload in plan:
                if kind == "idempotent":
                    results.append(payload)
                    continue
                piece = self._get_piece(pid)
                destination_station_id = payload
                waybill = self._get(self.waybills, piece.waybill_id, "waybill")
                if waybill.pickup_enabled:
                    # 启用站端提货：承运交付照常确认并计费，货件入目的站待领库存，
                    # 由授权的提货人后续到站领取（不直接进入 DELIVERED 终态）
                    receipt = self.receipts.issue(
                        "DELIVER", pid, {"report_id": report_id,
                                         "station_id": destination_station_id})
                    piece.custody = Custody.AWAITING_PICKUP
                    piece.delivered_station_id = destination_station_id
                    piece.delivered_at = self._time()
                    piece.car_id = None
                    piece.station_id = destination_station_id
                    piece.delivery_receipt_no = receipt.receipt_no
                    piece.delivery_report_id = report_id
                    piece.active_doc_id = None
                    piece.on_train_id = None
                    piece.station_available_at = None
                    if piece.active_booking_id is not None:
                        booking = self.bookings.get(piece.active_booking_id)
                        if booking is not None \
                                and booking.status is not BookingStatus.FULFILLED:
                            booking.status = BookingStatus.FULFILLED
                        piece.active_booking_id = None
                    self._record(
                        EventType.DELIVERED, pid, report_id=report_id,
                        driver_id=driver.id,
                        station_id=destination_station_id,
                        detail={"receipt_no": receipt.receipt_no,
                                "pickup_enabled": True},
                    )
                    if piece.agreed_freight is not None:
                        charge_pids.append(pid)
                    results.append({"piece_id": pid,
                                    "status": Custody.AWAITING_PICKUP.value,
                                    "receipt": receipt.to_dict(),
                                    "awaiting_pickup": True})
                    continue
                piece.custody = Custody.DELIVERED
                piece.delivered_station_id = destination_station_id
                piece.delivered_at = self._time()
                # 若还挂在未完结交接单上，交付后该件的换挂计划自然落空，
                # 但单据本身保持 OPEN 等待取消；交付事实不可被回写
                piece.active_doc_id = None
                # 调度订舱随交付完结：清除随车车次与办理中订舱
                piece.on_train_id = None
                piece.station_available_at = None
                if piece.active_booking_id is not None:
                    booking = self.bookings.get(piece.active_booking_id)
                    if booking is not None \
                            and booking.status is not BookingStatus.FULFILLED:
                        booking.status = BookingStatus.FULFILLED
                    piece.active_booking_id = None
                receipt = self.receipts.issue(
                    "DELIVER", pid, {"report_id": report_id,
                                     "station_id": destination_station_id})
                self._record(
                    EventType.DELIVERED, pid, report_id=report_id, driver_id=driver.id,
                    station_id=destination_station_id, car_id=driver.car_id,
                    detail={"receipt_no": receipt.receipt_no},
                )
                if piece.agreed_freight is not None:
                    charge_pids.append(pid)
                results.append({"piece_id": pid, "status": Custody.DELIVERED.value,
                                "receipt": receipt.to_dict()})
            # 最终交付后才产生应付：按交付时载车登记的承运方计费，每件最多一笔；
            # 同次交付内按货件 ID 排序分配计费序号（结算抵扣顺序的依据）
            charged: dict[str, Any] = {}
            for pid in sorted(charge_pids):
                piece = self.pieces[pid]
                car = self.cars[driver.car_id]
                payable = self.finance.create_payable(
                    piece_id=pid, carrier_id=car.carrier_id,
                    amount=piece.agreed_freight, report_id=report_id)
                charged[pid] = payable
            for line in results:
                payable = charged.get(line["piece_id"])
                if payable is not None:
                    line["payable"] = {
                        "carrier_id": payable.carrier_id,
                        "agreed_amount": payable.agreed_amount,
                        "currency": payable.currency,
                    }
            response = {"report_id": report_id, "action": "deliver", "results": results}
            self._store_report(report_id, response)
            return response

    @_persisted
    def cancel_doc(self, doc_id: str, reason: Optional[str] = None) -> HandoverDoc:
        """取消交接单（允许只完成部分）。

        * 旧车换挂单：未卸件保持/归位旧车（PLANNED 件本就还在旧车），
          已卸件留站端待装，已装件维持新车责任，**不回写**；
        * 站端装车单：未装件留站端；
        * 已交付件若曾挂本单，只清理条目状态，交付终态不动。
        """
        with self._lock:
            doc = self._require_open_doc(doc_id)
            for pid, item in doc.items.items():
                piece = self._get_piece(pid)
                if item.status is PlanStatus.LOADED:
                    # 已实际装入新车：责任随新车，取消不冲销
                    item.status = PlanStatus.CANCELLED
                    piece.active_doc_id = None
                    self._record(EventType.DOC_CANCELLED, pid, doc_id=doc.id,
                                 station_id=doc.station_id, car_id=doc.to_car_id,
                                 detail={"note": "already on to_car, custody unchanged"})
                    continue
                if item.status is PlanStatus.UNLOADED:
                    # 已卸未装：留站端，绝不回写为旧车仍载
                    if piece.custody is Custody.AT_STATION:
                        piece.station_id = doc.station_id  # 显式留守站端
                    item.status = PlanStatus.CANCELLED
                    piece.active_doc_id = None
                    self._record(EventType.DOC_CANCELLED, pid, doc_id=doc.id,
                                 station_id=doc.station_id,
                                 detail={"note": "kept at station"})
                    continue
                # PLANNED：未卸件仍归旧车（车源单）或留站端（站端单）
                if doc.is_car_sourced and piece.custody is Custody.ON_CAR:
                    piece.car_id = doc.from_car_id
                item.status = PlanStatus.CANCELLED
                piece.active_doc_id = None
                self._record(EventType.DOC_CANCELLED, pid, doc_id=doc.id,
                             station_id=doc.station_id,
                             from_car_id=doc.from_car_id, to_car_id=doc.to_car_id,
                             detail={"note": "not unloaded, stays with source"})
            doc.status = DocStatus.CANCELLED
            doc.cancelled_at = self._time()
            doc.cancel_reason = reason
            return doc

    # ------------------------------------------------------------ 查询

    def waybill_status(self, waybill_id: str) -> dict[str, Any]:
        """运单还差哪些件：逐件返回原始身份与当前责任状态。"""
        with self._lock:
            waybill = self._get(self.waybills, waybill_id, "waybill")
            pieces = [self._get_piece(pid) for pid in waybill.piece_ids]
            # 承运交付终态（DELIVERED）与提货流程终态（PICKED_UP）都算已办结；
            # 已交到站待领（AWAITING_PICKUP）的件承运侧已不再欠交
            settled_custodies = (Custody.DELIVERED, Custody.PICKED_UP,
                                 Custody.AWAITING_PICKUP)
            outstanding = [p for p in pieces if p.custody not in settled_custodies]
            return {
                "waybill": waybill.to_dict(),
                "total_pieces": len(pieces),
                "delivered_pieces": len(pieces) - len(outstanding),
                "outstanding_piece_ids": [p.id for p in outstanding],
                "pieces": [self._piece_view(p) for p in pieces],
                "complete": not outstanding,
            }

    def station_pending(self, station_id: str) -> dict[str, Any]:
        """站内待装：已卸到站端、尚未确认上新车的货件。"""
        with self._lock:
            station = self._get(self.stations, station_id, "station")
            pending = [p for p in self.pieces.values()
                       if p.custody is Custody.AT_STATION and p.station_id == station.id]
            return {
                "station": station.to_dict(),
                "count": len(pending),
                "pieces": [self._piece_view(p) for p in pending],
            }

    def driver_deliverable(self, driver_id: str, car_id: Optional[str] = None) -> dict[str, Any]:
        """司机当前还可以交付哪些件：其值乘车辆实际在载的未交付货件。"""
        with self._lock:
            driver = self._require_driver(driver_id)
            target_car = car_id or driver.car_id
            if target_car is None:
                raise StateError("司机当前没有值乘车辆，也未指定 car_id",
                                 code="DRIVER_NO_CAR")
            self._get(self.cars, target_car, "car")
            if car_id is not None and driver.car_id is not None and driver.car_id != car_id:
                raise ConflictError(
                    f"司机 {driver.id} 不值乘车辆 {car_id}",
                    code="DRIVER_CAR_MISMATCH",
                    details={"driver_car_id": driver.car_id, "requested_car_id": car_id},
                )
            pieces = [p for p in self.pieces.values()
                      if p.custody is Custody.ON_CAR and p.car_id == target_car]
            return {
                "driver_id": driver.id,
                "car_id": target_car,
                "count": len(pieces),
                "pieces": [self._piece_view(p) for p in pieces],
            }

    def piece_trace(self, piece_id: str) -> dict[str, Any]:
        """货件责任链全量轨迹（追加事件流）。"""
        with self._lock:
            piece = self._get_piece(piece_id)
            return {
                "piece": piece.to_dict(),
                "events": [e.to_dict() for e in self.events if e.piece_id == piece_id],
            }

    def get_doc(self, doc_id: str) -> HandoverDoc:
        with self._lock:
            return self._get_doc(doc_id)

    # ------------------------------------------------------------ 货运财务
    #
    # 薄封装：业务规则都在 FinanceLedger / MockPaymentGateway 内，
    # 这里负责实体存在性校验、加锁与持久化。

    @_persisted
    def register_carrier(self, code: str, name: Optional[str] = None,
                         carrier_id: Optional[str] = None):
        """登记承运方。"""
        return self.finance.register_carrier(code, name, carrier_id)

    def carrier_summary(self, carrier_id: str) -> dict[str, Any]:
        """承运方汇总：未付/多付总额与未决批次。"""
        with self._lock:
            return self.finance.carrier_summary(carrier_id)

    @_persisted
    def assign_car_carrier(self, car_id: str,
                           carrier_id: Optional[str] = None) -> Car:
        """交付前为车辆登记承运方（None 解除登记）。"""
        car = self._get(self.cars, car_id, "car")
        if carrier_id is not None:
            self.finance.require_carrier(carrier_id)
        car.carrier_id = carrier_id
        return car

    @_persisted
    def register_freight(self, piece_id: str, amount: Any) -> Piece:
        """交付前为货件登记约定运费（整数分，单一币种）。"""
        piece = self._get_piece(piece_id)
        if piece.custody in (Custody.DELIVERED, Custody.AWAITING_PICKUP,
                             Custody.PICKED_UP):
            raise StateError(
                f"货件 {piece_id} 已完成承运交付，应付已产生，不能再登记约定运费",
                code="PIECE_ALREADY_DELIVERED",
                details={"piece_id": piece_id})
        piece.agreed_freight = require_positive_cents(amount)
        return piece

    @_persisted
    def reduce_freight(self, piece_id: str, dispute_no: str,
                       amount: Any) -> dict[str, Any]:
        """交付后凭争议处理编号调减该件运费（幂等）。"""
        self._get_piece(piece_id)
        return self.finance.reduce_freight(dispute_no, piece_id, amount)

    def piece_payable(self, piece_id: str) -> dict[str, Any]:
        """单件应付视图：约定金额、调减后运费、已结算、剩余应付/多付。"""
        with self._lock:
            self._get_piece(piece_id)
            return self.finance.payable_view(piece_id)

    def carrier_payables(self, carrier_id: str) -> dict[str, Any]:
        """承运方全部应付明细（按交付接受顺序）。"""
        with self._lock:
            return self.finance.carrier_payables(carrier_id)

    @_persisted
    def initiate_settlement(self, carrier_id: str,
                            request_no: str) -> dict[str, Any]:
        """按承运方发起结算（业务编号幂等）。"""
        self.finance.require_carrier(carrier_id)
        return self.finance.initiate_settlement(carrier_id, request_no)

    @_persisted
    def apply_payment_result(self, batch_id: str,
                             result: str) -> dict[str, Any]:
        """模拟打款结果送达（回调通道）。"""
        return self.finance.apply_payment_result(batch_id, result)

    @_persisted
    def collect_payment_result(self, batch_id: str) -> dict[str, Any]:
        """主动向模拟打款端查询结果并收尾（丢失/重启恢复场景）。"""
        return self.finance.collect_payment_result(batch_id)

    def get_batch(self, batch_id: str) -> dict[str, Any]:
        """批次状态与逐笔明细（打款 + 抵扣）。"""
        with self._lock:
            return self.finance.require_batch(batch_id).to_dict()

    def list_batches(self, carrier_id: str) -> dict[str, Any]:
        """承运方全部结算批次。"""
        with self._lock:
            return self.finance.list_batches(carrier_id)

    @_persisted
    def mock_payment_set_outcome(self, batch_no: str,
                                 outcome: str) -> dict[str, Any]:
        """模拟打款端：按批次编号先确定成功或失败。"""
        return self.finance.payments.set_outcome(batch_no, outcome)

    def mock_payment_record(self, batch_no: str) -> dict[str, Any]:
        """模拟打款端记录查询（请求与已确定的结果）。"""
        with self._lock:
            record = self.finance.payments.get_record(batch_no)
            if record is None:
                raise NotFoundError(f"打款端没有批次记录: {batch_no}",
                                    code="PAYMENT_RECORD_NOT_FOUND")
            return record

    def mock_payment_records(self) -> dict[str, Any]:
        with self._lock:
            return {"records": self.finance.payments.list_records()}

    # ------------------------------------------------------------ 调度订舱
    #
    # 每次调度写入都带操作编号 op_no 与当前营业时刻 business_time（整数分钟）：
    #   * 同号同内容重送返回原结果，同号不同内容冲突（DISPATCH_OP_CONFLICT）；
    #   * 新操作的营业时刻不得倒退（BUSINESS_TIME_REGRESS）；
    #   * 写入成功后统一重验证未走路线，失效订舱按受理顺序自动改签。
    # 所有方法都在同一把重入锁内先校验后提交，无效操作或并发争抢
    # 不会留下部分订舱或移交状态。

    @staticmethod
    def _require_minutes(value: Any, field_name: str) -> int:
        """营业时刻/时刻字段必须为非负整数分钟（JSON true/false 也算 int，须排除）。"""
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValidationError(
                f"{field_name} 必须为非负整数分钟", code="INVALID_TIME",
                details={"field": field_name, "value": value})
        return value

    def _get_train(self, train_id: str) -> Train:
        return self._get(self.trains, train_id, "train")

    def _get_booking(self, booking_id: str) -> Booking:
        return self._get(self.bookings, booking_id, "booking")

    def _check_op_no(self, op_no: Any) -> str:
        if not op_no or not isinstance(op_no, str) or not op_no.strip():
            raise ValidationError("op_no 必填，用于调度写入幂等识别",
                                  code="MISSING_FIELD",
                                  details={"field": "op_no"})
        return op_no

    def _dispatch_write(self, op_no: Any, business_time: Any,
                        content: dict[str, Any],
                        fn: Callable[[int], dict[str, Any]]) -> dict[str, Any]:
        """调度写入骨架：操作编号幂等 + 营业时刻单调 + 改签重验证。

        ``fn`` 接收生效后的营业时刻，须先校验后提交；任何异常都会回滚
        营业时刻且不记录操作编号，保证无效操作不留痕迹。
        """
        with self._lock:
            op_no = self._check_op_no(op_no)
            bt = self._require_minutes(business_time, "business_time")
            canonical = json.dumps(content, ensure_ascii=False, sort_keys=True)
            seen = self._dispatch_ops.get(op_no)
            if seen is not None:
                if seen["content"] != canonical:
                    raise ConflictError(
                        f"操作编号 {op_no} 已用于其它内容",
                        code="DISPATCH_OP_CONFLICT",
                        details={"op_no": op_no})
                return {"replayed": True, **seen["response"]}
            if bt < self._business_time:
                raise StateError(
                    f"营业时刻不得倒退：当前 {self._business_time}，本次 {bt}",
                    code="BUSINESS_TIME_REGRESS",
                    details={"current_business_time": self._business_time,
                             "requested": bt})
            old_bt = self._business_time
            self._business_time = bt
            try:
                result = fn(bt)
                rebooking = self._revalidate_bookings()
            except Exception:
                self._business_time = old_bt
                raise
            result["rebooking"] = rebooking
            result["business_time"] = self._business_time
            self._dispatch_ops[op_no] = {"content": canonical, "response": result}
            return result

    # ---- 车次发布 / 改点 / 取消 ----

    @_persisted
    def publish_train(self, op_no: Any, business_time: Any, train_no: Any,
                      car_id: Any, origin_station_id: Any, dest_station_id: Any,
                      planned_departure: Any, planned_arrival: Any, capacity: Any,
                      train_id: Optional[str] = None) -> dict[str, Any]:
        """发布点到点车次。"""
        content = {"action": "publish_train", "train_no": train_no,
                   "car_id": car_id, "origin_station_id": origin_station_id,
                   "dest_station_id": dest_station_id,
                   "planned_departure": planned_departure,
                   "planned_arrival": planned_arrival, "capacity": capacity,
                   "business_time": business_time}

        def _do(bt: int) -> dict[str, Any]:
            self._get(self.cars, car_id, "car")
            self._get(self.stations, origin_station_id, "station")
            self._get(self.stations, dest_station_id, "station")
            if origin_station_id == dest_station_id:
                raise ValidationError("车次起点站与终点站不能相同",
                                      code="SAME_STATION")
            if not train_no or not isinstance(train_no, str) \
                    or not train_no.strip():
                raise ValidationError("车次编号必填", code="INVALID_TRAIN_NO")
            if any(t.train_no == train_no for t in self.trains.values()):
                raise ValidationError(f"车次编号已存在: {train_no}",
                                      code="TRAIN_NO_DUPLICATE")
            dep = self._require_minutes(planned_departure, "planned_departure")
            arr = self._require_minutes(planned_arrival, "planned_arrival")
            if arr <= dep:
                raise ValidationError("预计到达必须晚于预计发车",
                                      code="INVALID_TIME")
            if dep < bt:
                raise StateError("计划出发早于当前营业时刻",
                                 code="DEPARTURE_IN_PAST",
                                 details={"planned_departure": dep,
                                          "business_time": bt})
            if isinstance(capacity, bool) or not isinstance(capacity, int) \
                    or capacity <= 0:
                raise ValidationError("容量必须为正整数（以件计）",
                                      code="INVALID_CAPACITY")
            train = Train(
                id=train_id or new_id("trn"), train_no=train_no, car_id=car_id,
                origin_station_id=origin_station_id,
                dest_station_id=dest_station_id,
                planned_departure=dep, planned_arrival=arr, capacity=capacity)
            self.trains[train.id] = train
            return {"train": self._train_view(train)}

        return self._dispatch_write(op_no, business_time, content, _do)

    @_persisted
    def reschedule_train(self, train_id: str, op_no: Any, business_time: Any,
                         planned_departure: Any, planned_arrival: Any
                         ) -> dict[str, Any]:
        """发车前修改预计发到时间。"""
        content = {"action": "reschedule_train", "train_id": train_id,
                   "planned_departure": planned_departure,
                   "planned_arrival": planned_arrival,
                   "business_time": business_time}

        def _do(bt: int) -> dict[str, Any]:
            train = self._get_train(train_id)
            if train.status is not TrainStatus.SCHEDULED:
                raise StateError(
                    f"车次 {train.train_no} 已 {train.status.value}，不能改发到时间",
                    code="TRAIN_NOT_SCHEDULED",
                    details={"train_id": train.id, "status": train.status.value})
            dep = self._require_minutes(planned_departure, "planned_departure")
            arr = self._require_minutes(planned_arrival, "planned_arrival")
            if arr <= dep:
                raise ValidationError("预计到达必须晚于预计发车",
                                      code="INVALID_TIME")
            if dep < bt:
                raise StateError("计划出发早于当前营业时刻",
                                 code="DEPARTURE_IN_PAST",
                                 details={"planned_departure": dep,
                                          "business_time": bt})
            train.planned_departure = dep
            train.planned_arrival = arr
            return {"train": self._train_view(train)}

        return self._dispatch_write(op_no, business_time, content, _do)

    @_persisted
    def cancel_train(self, train_id: str, op_no: Any,
                     business_time: Any) -> dict[str, Any]:
        """发车前取消车次（停运）；已发出、在途与到站记录继续有效。"""
        content = {"action": "cancel_train", "train_id": train_id,
                   "business_time": business_time}

        def _do(bt: int) -> dict[str, Any]:
            train = self._get_train(train_id)
            if train.status is not TrainStatus.SCHEDULED:
                raise StateError(
                    f"车次 {train.train_no} 已 {train.status.value}，不能取消",
                    code="TRAIN_NOT_SCHEDULED",
                    details={"train_id": train.id, "status": train.status.value})
            train.status = TrainStatus.CANCELLED
            train.cancelled_at = bt
            return {"train": self._train_view(train)}

        return self._dispatch_write(op_no, business_time, content, _do)

    # ---- 发车 / 到站 ----

    @_persisted
    def confirm_departure(self, train_id: str, op_no: Any, business_time: Any,
                          piece_ids: Any) -> dict[str, Any]:
        """在车次公布的出发时刻提交实际装走清单并确认发车。

        清单只能包含该站实际待装、下一段已订该车次的货件，可以为空；
        确认后清单冻结，任何后来的操作都不能改动。
        """
        content = {"action": "confirm_departure", "train_id": train_id,
                   "piece_ids": list(piece_ids) if piece_ids else [],
                   "business_time": business_time}

        def _do(bt: int) -> dict[str, Any]:
            train = self._get_train(train_id)
            if train.status is not TrainStatus.SCHEDULED:
                raise StateError(
                    f"车次 {train.train_no} 已 {train.status.value}，不能确认发车",
                    code="TRAIN_NOT_SCHEDULED",
                    details={"train_id": train.id, "status": train.status.value})
            if bt < train.planned_departure:
                raise StateError(
                    f"未到车次 {train.train_no} 公布的出发时刻 "
                    f"{train.planned_departure}（当前营业时刻 {bt}）",
                    code="TRAIN_NOT_DUE",
                    details={"planned_departure": train.planned_departure,
                             "business_time": bt})
            if any(t.id != train.id and t.car_id == train.car_id
                   and t.status is TrainStatus.DEPARTED
                   for t in self.trains.values()):
                raise ConflictError(
                    f"车辆 {train.car_id} 仍在途，不能确认该车再次发车",
                    code="CAR_IN_TRANSIT",
                    details={"car_id": train.car_id})
            if piece_ids is None:
                ids: list[str] = []
            elif not isinstance(piece_ids, list):
                raise ValidationError("piece_ids 必须为数组")
            else:
                ids = list(piece_ids)
            if len(set(ids)) != len(ids):
                raise ValidationError("装车清单内货件重复")

            # ---- 校验阶段：全部通过后才提交，保证不留下部分移交状态 ----
            for pid in ids:
                piece = self._get_piece(pid)
                if piece.custody is not Custody.AT_STATION \
                        or piece.station_id != train.origin_station_id:
                    raise ConflictError(
                        f"货件 {pid} 不在车次起点站实际待装",
                        code="PIECE_NOT_AT_STATION",
                        details={"piece_id": pid,
                                 "custody": piece.custody.value,
                                 "station_id": piece.station_id,
                                 "origin_station_id": train.origin_station_id})
                booking = self.bookings.get(piece.active_booking_id or "")
                nxt = booking.next_leg() if booking is not None else None
                if nxt is None or nxt.train_id != train.id:
                    raise ConflictError(
                        f"货件 {pid} 下一段未订车次 {train.train_no}，不能装走",
                        code="PIECE_NOT_BOOKED_ON_TRAIN",
                        details={"piece_id": pid, "train_id": train.id})

            # ---- 提交阶段 ----
            train.status = TrainStatus.DEPARTED
            train.actual_departure = bt
            train.manifest = ids  # 冻结实际发车清单
            for pid in ids:
                piece = self.pieces[pid]
                booking = self.bookings[piece.active_booking_id]
                leg = booking.next_leg()
                assert leg is not None and leg.train_id == train.id
                leg.status = LegStatus.BOARDED
                piece.custody = Custody.ON_CAR
                piece.car_id = train.car_id
                piece.station_id = None
                piece.on_train_id = train.id
                piece.station_available_at = None
                self._record(
                    EventType.BOARDED_TRAIN, pid,
                    car_id=train.car_id, station_id=train.origin_station_id,
                    detail={"train_id": train.id, "train_no": train.train_no,
                            "dest_station_id": train.dest_station_id,
                            "booking_id": booking.id, "business_time": bt})
            return {"train": self._train_view(train),
                    "boarded_piece_ids": list(ids)}

        return self._dispatch_write(op_no, business_time, content, _do)

    @_persisted
    def confirm_arrival(self, train_id: str, op_no: Any, business_time: Any,
                        actual_arrival: Any) -> dict[str, Any]:
        """报告实际到达时刻：中转件入站待装，到目的站的件留车上等交付。"""
        content = {"action": "confirm_arrival", "train_id": train_id,
                   "actual_arrival": actual_arrival,
                   "business_time": business_time}

        def _do(bt: int) -> dict[str, Any]:
            train = self._get_train(train_id)
            if train.status is not TrainStatus.DEPARTED:
                raise StateError(
                    f"车次 {train.train_no} 未在途（{train.status.value}），不能确认到站",
                    code="TRAIN_NOT_DEPARTED",
                    details={"train_id": train.id, "status": train.status.value})
            arr = self._require_minutes(actual_arrival, "actual_arrival")
            if train.actual_departure is not None \
                    and arr < train.actual_departure:
                raise ValidationError("实际到达不能早于实际发车",
                                      code="INVALID_TIME")
            if arr > bt:
                raise ValidationError("实际到达不能晚于当前营业时刻",
                                      code="INVALID_TIME")
            train.status = TrainStatus.ARRIVED
            train.actual_arrival = arr
            arrived: list[dict[str, Any]] = []
            for pid in (train.manifest or []):
                piece = self.pieces[pid]
                booking = self.bookings.get(piece.active_booking_id or "")
                if booking is not None:
                    for leg in booking.boarded_legs():
                        if leg.train_id == train.id:
                            leg.status = LegStatus.DONE
                piece.train_rides.append({
                    "train_id": train.id, "train_no": train.train_no,
                    "origin_station_id": train.origin_station_id,
                    "dest_station_id": train.dest_station_id,
                    "departed_at": train.actual_departure, "arrived_at": arr})
                waybill = self.waybills.get(piece.waybill_id)
                if waybill is not None \
                        and waybill.destination_station_id == train.dest_station_id:
                    # 到目的站：留在该车上等原交付操作确认（即使已晚于订舱时限）
                    if booking is not None:
                        booking.status = BookingStatus.FULFILLED
                    self._record(
                        EventType.ARRIVED_AT_DESTINATION, pid,
                        car_id=train.car_id, station_id=train.dest_station_id,
                        detail={"train_id": train.id, "train_no": train.train_no,
                                "actual_arrival": arr})
                    arrived.append({"piece_id": pid,
                                    "disposition": "ON_CAR_AT_DESTINATION",
                                    "station_id": train.dest_station_id,
                                    "car_id": train.car_id})
                else:
                    # 中转件入站待装；实际到达至少 15 分钟后才能接续
                    piece.custody = Custody.AT_STATION
                    piece.station_id = train.dest_station_id
                    piece.car_id = None
                    piece.on_train_id = None
                    piece.station_available_at = arr
                    self._record(
                        EventType.ALIGHTED_TRAIN, pid,
                        station_id=train.dest_station_id,
                        detail={"train_id": train.id, "train_no": train.train_no,
                                "actual_arrival": arr,
                                "connect_after": arr + TRANSFER_MINUTES})
                    arrived.append({"piece_id": pid, "disposition": "AT_STATION",
                                    "station_id": train.dest_station_id})
            return {"train": self._train_view(train), "arrived": arrived}

        return self._dispatch_write(op_no, business_time, content, _do)

    # ---- 订舱 / 重试 ----

    @_persisted
    def create_booking(self, op_no: Any, business_time: Any, piece_id: Any,
                       latest_arrival: Any,
                       booking_id: Optional[str] = None) -> dict[str, Any]:
        """订舱：一件无未完结交接单的站内待装货件 + 最晚到达时刻。

        目的站取自运单；确认须占住全程每段一个位置；无解时货件保持待安排，
        可补开车次后为同一订舱重试（保留原时限及受理顺序）。
        """
        content = {"action": "create_booking", "piece_id": piece_id,
                   "latest_arrival": latest_arrival,
                   "business_time": business_time}

        def _do(bt: int) -> dict[str, Any]:
            piece = self._get_piece(piece_id)
            if piece.custody is Custody.DELIVERED:
                raise ConflictError(f"货件 {piece_id} 已完成最终交付",
                                    code="PIECE_ALREADY_DELIVERED",
                                    details={"piece_id": piece_id})
            if piece.custody is not Custody.AT_STATION:
                raise ConflictError(
                    f"订舱仅受理站内待装货件，货件 {piece_id} 当前 "
                    f"{piece.custody.value}",
                    code="PIECE_NOT_AT_STATION",
                    details={"piece_id": piece_id,
                             "custody": piece.custody.value})
            if piece.active_doc_id is not None:
                raise ConflictError(
                    f"货件 {piece_id} 有未完结交接单，不能订舱",
                    code="PIECE_ALREADY_PLANNED",
                    details={"piece_id": piece_id,
                             "active_doc_id": piece.active_doc_id})
            if piece.active_booking_id is not None:
                raise ConflictError(
                    f"货件 {piece_id} 已有办理中的订舱 "
                    f"{piece.active_booking_id}",
                    code="PIECE_ALREADY_BOOKED",
                    details={"piece_id": piece_id,
                             "booking_id": piece.active_booking_id})
            waybill = self._get(self.waybills, piece.waybill_id, "waybill")
            dest_station_id = waybill.destination_station_id
            if piece.station_id == dest_station_id:
                raise StateError("货件已在运单目的站，无需订舱",
                                 code="ALREADY_AT_DESTINATION",
                                 details={"piece_id": piece_id,
                                          "station_id": piece.station_id})
            latest = self._require_minutes(latest_arrival, "latest_arrival")
            if booking_id is not None and booking_id in self.bookings:
                raise ValidationError(f"订舱编号已存在: {booking_id}",
                                      code="BOOKING_ID_DUPLICATE")
            self._booking_seq += 1
            booking = Booking(
                id=booking_id or new_id("bk"), piece_id=piece.id,
                origin_station_id=piece.station_id,
                dest_station_id=dest_station_id, latest_arrival=latest,
                accept_seq=self._booking_seq, created_business_time=bt)
            piece.active_booking_id = booking.id
            self.bookings[booking.id] = booking
            self._replan_booking(booking, piece)
            if booking.status is BookingStatus.SCHEDULED:
                self._record(
                    EventType.BOOKING_CREATED, piece.id,
                    station_id=piece.station_id,
                    detail={"booking_id": booking.id, "latest_arrival": latest,
                            "train_nos": [self._train_no(l.train_id)
                                          for l in booking.planned_legs()]})
            else:
                self._record(
                    EventType.BOOKING_PENDING, piece.id,
                    station_id=piece.station_id,
                    detail={"booking_id": booking.id, "latest_arrival": latest,
                            "reason": "NO_FEASIBLE_ROUTE"})
            return {"booking": self._booking_view(booking)}

        return self._dispatch_write(op_no, business_time, content, _do)

    @_persisted
    def retry_booking(self, booking_id: str, op_no: Any,
                      business_time: Any) -> dict[str, Any]:
        """为待安排的同一订舱重试（保留原时限及受理顺序）。"""
        content = {"action": "retry_booking", "booking_id": booking_id,
                   "business_time": business_time}

        def _do(bt: int) -> dict[str, Any]:
            booking = self._get_booking(booking_id)
            if booking.status is not BookingStatus.UNSCHEDULED:
                raise StateError(
                    f"订舱 {booking_id} 当前为 {booking.status.value}，"
                    f"仅待安排的订舱可重试",
                    code="BOOKING_NOT_PENDING",
                    details={"booking_id": booking_id,
                             "status": booking.status.value})
            piece = self._get_piece(booking.piece_id)
            self._replan_booking(booking, piece)
            if booking.status is BookingStatus.SCHEDULED:
                self._record(
                    EventType.BOOKING_REBOOKED, piece.id,
                    station_id=piece.station_id,
                    detail={"booking_id": booking.id,
                            "train_nos": [self._train_no(l.train_id)
                                          for l in booking.planned_legs()],
                            "trigger": "retry"})
            return {"booking": self._booking_view(booking)}

        return self._dispatch_write(op_no, business_time, content, _do)

    # ---- 改签（内部） ----

    def _train_no(self, train_id: str) -> Optional[str]:
        train = self.trains.get(train_id)
        return train.train_no if train is not None else None

    def _train_occupancy(self) -> dict[str, int]:
        """各车次当前占位数（PLANNED 占位 + BOARDED 实际在载）。"""
        occ: dict[str, int] = {}
        for booking in self.bookings.values():
            for leg in booking.legs:
                if leg.status in (LegStatus.PLANNED, LegStatus.BOARDED):
                    occ[leg.train_id] = occ.get(leg.train_id, 0) + 1
        return occ

    def _booking_start(self, booking: Booking, piece: Piece
                       ) -> tuple[Optional[str], int]:
        """改订起点与可接续时刻：实际所在站，或在途车次的到站点。

        在途货件按预计到达和当前营业时刻中的较晚值计算接续（+15 分钟）；
        站内货件若系随车实际到达，至少 15 分钟后才能接续。
        """
        if piece.on_train_id is not None:
            train = self.trains.get(piece.on_train_id)
            if train is not None and train.status is TrainStatus.DEPARTED:
                earliest = max(train.planned_arrival,
                               self._business_time) + TRANSFER_MINUTES
                return train.dest_station_id, earliest
        earliest = self._business_time
        if piece.station_available_at is not None:
            earliest = max(earliest,
                           piece.station_available_at + TRANSFER_MINUTES)
        return piece.station_id, earliest

    def _release_planned_legs(self, booking: Booking) -> None:
        """释放全部未发车的占位（已发出的在途段不动）。"""
        for leg in booking.legs:
            if leg.status is LegStatus.PLANNED:
                leg.status = LegStatus.RELEASED

    def _replan_booking(self, booking: Booking, piece: Piece) -> None:
        """为订舱重新规划余程：先释放未发车占位，再一次占齐余程。

        无解时不留半条路线的占位，订舱置为待安排。
        """
        self._release_planned_legs(booking)
        from_station_id, earliest = self._booking_start(booking, piece)
        route = find_route(list(self.trains.values()), self._train_occupancy(),
                           from_station_id, earliest,
                           booking.dest_station_id, booking.latest_arrival)
        kept = [l for l in booking.legs
                if l.status in (LegStatus.DONE, LegStatus.BOARDED)]
        if route is None or from_station_id is None:
            booking.legs = kept
            booking.status = BookingStatus.UNSCHEDULED
            return
        seq = max((l.seq for l in booking.legs), default=0)
        new_legs: list[BookingLeg] = []
        for train in route:
            seq += 1
            new_legs.append(BookingLeg(
                seq=seq, train_id=train.id,
                origin_station_id=train.origin_station_id,
                dest_station_id=train.dest_station_id))
        booking.legs = kept + new_legs
        booking.status = BookingStatus.SCHEDULED

    def _route_feasible(self, booking: Booking) -> bool:
        """既有未走路线在当前营业时刻与车次状态下是否仍可执行。"""
        piece = self.pieces.get(booking.piece_id)
        if piece is None or piece.custody is Custody.DELIVERED:
            return True  # 防御：已交付的订舱不再改签
        planned = booking.planned_legs()
        station_id, earliest = self._booking_start(booking, piece)
        if not planned:
            return station_id == booking.dest_station_id
        for leg in planned:
            train = self.trains.get(leg.train_id)
            if train is None or train.status is not TrainStatus.SCHEDULED:
                return False
            if train.origin_station_id != station_id:
                return False
            if train.planned_departure < earliest:
                return False
            earliest = train.planned_arrival + TRANSFER_MINUTES
            station_id = train.dest_station_id
        if station_id != booking.dest_station_id:
            return False
        last = self.trains[planned[-1].train_id]
        return last.planned_arrival <= booking.latest_arrival

    def _revalidate_bookings(self) -> dict[str, Any]:
        """营业时刻或车次状态变化后重验证所有未走路线并自动改签。

        仍可执行的订舱保留原位置；受影响件先全部释放未发车占位，
        再按原订舱受理顺序改订；无解则待安排，不留半条路线的占位。
        """
        summary: dict[str, Any] = {"released_booking_ids": [],
                                   "rebooked_booking_ids": [],
                                   "unscheduled_booking_ids": []}
        affected = [b for b in sorted(self.bookings.values(),
                                      key=lambda b: b.accept_seq)
                    if b.status is BookingStatus.SCHEDULED
                    and not self._route_feasible(b)]
        if not affected:
            return summary
        for booking in affected:  # 先全部释放未发车占位
            self._release_planned_legs(booking)
            summary["released_booking_ids"].append(booking.id)
        for booking in affected:  # 再按受理顺序改订
            piece = self.pieces[booking.piece_id]
            released_nos = [self._train_no(l.train_id) for l in booking.legs
                            if l.status is LegStatus.RELEASED]
            self._replan_booking(booking, piece)
            if booking.status is BookingStatus.SCHEDULED:
                summary["rebooked_booking_ids"].append(booking.id)
                self._record(
                    EventType.BOOKING_REBOOKED, piece.id,
                    station_id=piece.station_id, car_id=piece.car_id,
                    detail={"booking_id": booking.id,
                            "released_train_nos": released_nos,
                            "train_nos": [self._train_no(l.train_id)
                                          for l in booking.planned_legs()],
                            "trigger": "revalidate"})
            else:
                summary["unscheduled_booking_ids"].append(booking.id)
                self._record(
                    EventType.BOOKING_PENDING, piece.id,
                    station_id=piece.station_id, car_id=piece.car_id,
                    detail={"booking_id": booking.id,
                            "released_train_nos": released_nos,
                            "reason": "NO_FEASIBLE_ROUTE"})
        return summary

    # ---- 调度查询 ----

    def _train_view(self, train: Train) -> dict[str, Any]:
        occupied = self._train_occupancy().get(train.id, 0)
        legs = []
        for booking in self.bookings.values():
            for leg in booking.legs:
                if leg.train_id == train.id and leg.status in (
                        LegStatus.PLANNED, LegStatus.BOARDED):
                    legs.append({"booking_id": booking.id,
                                 "piece_id": booking.piece_id,
                                 "status": leg.status.value})
        return {
            "id": train.id,
            "train_no": train.train_no,
            "car_id": train.car_id,
            "origin_station_id": train.origin_station_id,
            "dest_station_id": train.dest_station_id,
            "planned_departure": train.planned_departure,
            "planned_arrival": train.planned_arrival,
            "actual_departure": train.actual_departure,
            "actual_arrival": train.actual_arrival,
            "status": train.status.value,
            "capacity": train.capacity,
            "occupied": occupied,
            "remaining": train.capacity - occupied,
            # 实际发车清单：未发车为 None，发车后冻结（可为空列表）
            "manifest": (list(train.manifest)
                         if train.manifest is not None else None),
            "legs": legs,
        }

    def _booking_view(self, booking: Booking) -> dict[str, Any]:
        legs = []
        for leg in sorted(booking.legs, key=lambda l: l.seq):
            train = self.trains.get(leg.train_id)
            legs.append({
                "seq": leg.seq,
                "train_id": leg.train_id,
                "train_no": train.train_no if train else None,
                "origin_station_id": leg.origin_station_id,
                "dest_station_id": leg.dest_station_id,
                "planned_departure": train.planned_departure if train else None,
                "planned_arrival": train.planned_arrival if train else None,
                "train_status": train.status.value if train else None,
                "status": leg.status.value,
            })
        remaining = [l for l in legs
                     if l["status"] in (LegStatus.PLANNED.value,
                                        LegStatus.BOARDED.value)]
        return {
            "id": booking.id,
            "piece_id": booking.piece_id,
            "origin_station_id": booking.origin_station_id,
            "dest_station_id": booking.dest_station_id,
            "latest_arrival": booking.latest_arrival,
            "accept_seq": booking.accept_seq,
            "status": booking.status.value,
            "created_business_time": booking.created_business_time,
            "legs": legs,
            "remaining_legs": remaining,
        }

    def _actual_position(self, piece: Piece) -> dict[str, Any]:
        if piece.custody is Custody.AT_STATION:
            return {"kind": "AT_STATION", "station_id": piece.station_id}
        if piece.custody is Custody.ON_CAR:
            if piece.on_train_id is not None:
                train = self.trains.get(piece.on_train_id)
                if train is not None and train.status is TrainStatus.DEPARTED:
                    return {"kind": "IN_TRANSIT", "train_id": train.id,
                            "train_no": train.train_no, "car_id": piece.car_id,
                            "dest_station_id": train.dest_station_id}
                if train is not None and train.status is TrainStatus.ARRIVED:
                    return {"kind": "ON_CAR_AT_STATION",
                            "station_id": train.dest_station_id,
                            "car_id": piece.car_id, "train_id": train.id}
            return {"kind": "ON_CAR", "car_id": piece.car_id}
        return {"kind": "DELIVERED",
                "station_id": piece.delivered_station_id}

    def _waiting_reason(self, piece: Piece,
                        booking: Optional[Booking]) -> Optional[dict[str, Any]]:
        if piece.custody is Custody.DELIVERED or booking is None:
            return None
        if booking.status is BookingStatus.UNSCHEDULED:
            return {"reason": "NO_FEASIBLE_ROUTE",
                    "detail": "暂无可行路线，货件待安排；可补开车次后为同一订舱重试"}
        if booking.status is BookingStatus.FULFILLED:
            return {"reason": "AWAITING_DELIVERY",
                    "detail": "已到目的站，留在车上等待原交付操作确认"}
        if piece.on_train_id is not None:
            train = self.trains.get(piece.on_train_id)
            if train is not None and train.status is TrainStatus.DEPARTED:
                return {"reason": "IN_TRANSIT", "train_no": train.train_no,
                        "dest_station_id": train.dest_station_id}
        nxt = booking.next_leg()
        if nxt is not None:
            train = self.trains.get(nxt.train_id)
            return {"reason": "WAITING_TRAIN",
                    "train_no": train.train_no if train else None,
                    "planned_departure": (train.planned_departure
                                          if train else None),
                    "station_id": nxt.origin_station_id}
        return None

    def list_trains(self) -> dict[str, Any]:
        """全部车次（含余量）。"""
        with self._lock:
            return {"business_time": self._business_time,
                    "trains": [self._train_view(t)
                               for t in self.trains.values()]}

    def get_train_view(self, train_id: str) -> dict[str, Any]:
        """单车次：余量、实际发车清单与占位明细。"""
        with self._lock:
            train = self._get_train(train_id)
            return {"business_time": self._business_time,
                    "train": self._train_view(train)}

    def get_booking_view(self, booking_id: str) -> dict[str, Any]:
        with self._lock:
            return {"business_time": self._business_time,
                    "booking": self._booking_view(self._get_booking(booking_id))}

    def piece_dispatch_view(self, piece_id: str) -> dict[str, Any]:
        """货件调度视图：实际位置、已走车次、余程及等待原因。"""
        with self._lock:
            piece = self._get_piece(piece_id)
            booking = self.bookings.get(piece.active_booking_id or "")
            booking_view = self._booking_view(booking) if booking else None
            return {
                "piece_id": piece.id,
                "custody": piece.custody.value,
                "business_time": self._business_time,
                "actual_position": self._actual_position(piece),
                "rides": [dict(r) for r in piece.train_rides],
                "booking": booking_view,
                "remaining_legs": (booking_view["remaining_legs"]
                                   if booking_view else []),
                "waiting": self._waiting_reason(piece, booking),
            }

    def dispatch_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "business_time": self._business_time,
                "train_count": len(self.trains),
                "booking_count": len(self.bookings),
                "unscheduled_booking_ids": [
                    b.id for b in self.bookings.values()
                    if b.status is BookingStatus.UNSCHEDULED],
            }

    # ------------------------------------------------------------ 目的站提货
    #
    # 提货台账（PickupLedger）持有授权链、备货单、确认与凭证；本服务负责
    # 加锁、持久化与身份核对。所有写操作带 op_no，按（身份作用域+身份+编号）
    # 幂等：同号同内容重送回放原结果，同号改内容报 PICKUP_OP_CONFLICT。

    # ---- 主数据 ----

    @_persisted
    def register_forwarder(self, code: str, name: Optional[str] = None,
                           forwarder_id: Optional[str] = None):
        with self._lock:
            return self.pickup.register_forwarder(code, name, forwarder_id)

    @_persisted
    def register_consignee(self, code: str, name: Optional[str] = None,
                           consignee_id: Optional[str] = None):
        with self._lock:
            return self.pickup.register_consignee(code, name, consignee_id)

    @_persisted
    def register_station_staff(self, code: str, station_id: str,
                               name: Optional[str] = None,
                               staff_id: Optional[str] = None):
        with self._lock:
            return self.pickup.register_staff(
                code, station_id, name, staff_id)

    # ---- 启用 / 授权 / 撤回 ----

    @_persisted
    def enable_pickup(self, forwarder_id: str, waybill_id: str,
                      assignments: dict[str, str], op_no: Any) -> dict[str, Any]:
        with self._lock:
            return self.pickup.enable_waybill_pickup(
                forwarder_id, waybill_id, assignments, op_no)

    @_persisted
    def delegate_pickup(self, consignee_id: str, piece_ids: list[str],
                        to_consignee_id: str, deadline: Any,
                        op_no: Any) -> dict[str, Any]:
        with self._lock:
            return self.pickup.delegate(
                consignee_id, piece_ids, to_consignee_id, deadline, op_no)

    @_persisted
    def revoke_grant(self, consignee_id: str, auth_id: str,
                     op_no: Any) -> dict[str, Any]:
        with self._lock:
            return self.pickup.revoke(consignee_id, auth_id, op_no)

    # ---- 备货单 / 确认 / 交出 / 退库 ----

    @_persisted
    def create_prep_order(self, staff_id: str, consignee_id: str,
                          piece_ids: list[str], op_no: Any,
                          order_id: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            return self.pickup.create_prep_order(
                staff_id, consignee_id, piece_ids, op_no, order_id)

    @_persisted
    def confirm_pickup(self, consignee_id: str, order_id: str,
                       piece_ids: list[str], op_no: Any) -> dict[str, Any]:
        with self._lock:
            return self.pickup.confirm_pickup(
                consignee_id, order_id, piece_ids, op_no)

    @_persisted
    def handover_pickup(self, staff_id: str, order_id: str,
                        confirmation_id: str, op_no: Any) -> dict[str, Any]:
        with self._lock:
            return self.pickup.handover(
                staff_id, order_id, confirmation_id, op_no)

    @_persisted
    def return_prep_pieces(self, staff_id: str, order_id: str,
                           piece_ids: list[str], op_no: Any,
                           reason: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            return self.pickup.return_pieces(
                staff_id, order_id, piece_ids, op_no, reason)

    # ---- 查询 ----

    def station_pickup_inventory(self, station_id: str) -> dict[str, Any]:
        with self._lock:
            self._get(self.stations, station_id, "station")
            return self.pickup.station_inventory(station_id)

    def consignee_pickup_pieces(self, consignee_id: str) -> dict[str, Any]:
        with self._lock:
            return self.pickup.consignee_pieces(consignee_id)

    def consignee_prep_orders(self, consignee_id: str) -> dict[str, Any]:
        with self._lock:
            return self.pickup.consignee_orders(consignee_id)

    def consignee_vouchers(self, consignee_id: str) -> dict[str, Any]:
        with self._lock:
            return self.pickup.consignee_vouchers(consignee_id)

    def get_prep_order(self, order_id: str) -> dict[str, Any]:
        with self._lock:
            return self.pickup.get_order_view(order_id)

    def get_pickup_voucher(self, voucher_no: str) -> dict[str, Any]:
        with self._lock:
            return self.pickup.get_voucher(voucher_no)

    def station_pickup_vouchers(self, station_id: str) -> dict[str, Any]:
        with self._lock:
            self._get(self.stations, station_id, "station")
            return self.pickup.station_vouchers(station_id)

    def piece_pickup_view(self, piece_id: str) -> dict[str, Any]:
        with self._lock:
            return self.pickup.piece_pickup_view(piece_id)

    def pickup_server_time(self) -> dict[str, Any]:
        with self._lock:
            return self.pickup.server_time()

    # ------------------------------------------------------------ 内部工具

    def _assert_driver_on_car(self, driver: Driver, car_id: Optional[str]) -> None:
        if driver.car_id is None:
            raise StateError(f"司机 {driver.id} 当前没有值乘车辆", code="DRIVER_NO_CAR")
        if driver.car_id != car_id:
            raise ConflictError(
                f"司机 {driver.id} 不值乘车辆 {car_id}（实际值乘 {driver.car_id}）",
                code="DRIVER_CAR_MISMATCH",
                details={"driver_car_id": driver.car_id, "required_car_id": car_id},
            )

    def _validate_batch(self, doc: HandoverDoc, piece_ids: list[str]) -> None:
        if not piece_ids:
            raise ValidationError("piece_ids 不能为空")
        if len(set(piece_ids)) != len(piece_ids):
            raise ValidationError("piece_ids 重复")
        for pid in piece_ids:
            if pid not in doc.items:
                raise ValidationError(
                    f"货件 {pid} 不属于交接单 {doc.doc_no}",
                    code="PIECE_NOT_IN_DOC",
                    details={"piece_id": pid, "doc_id": doc.id},
                )

    def _idempotent_line(self, piece: Piece, action: str,
                         original_report_id: Optional[str]) -> dict[str, Any]:
        return {
            "piece_id": piece.id,
            "status": piece.custody.value,
            "idempotent": True,
            "original_report_id": original_report_id,
            "action": action,
        }

    def _maybe_complete(self, doc: HandoverDoc) -> None:
        if doc.status is not DocStatus.OPEN:
            return
        if all(it.status is PlanStatus.LOADED for it in doc.items.values()):
            doc.status = DocStatus.COMPLETED
            doc.completed_at = self._time()
            for pid in doc.items:
                piece = self.pieces[pid]
                piece.active_doc_id = None
                self._record(EventType.DOC_COMPLETED, pid, doc_id=doc.id,
                             station_id=doc.station_id, car_id=doc.to_car_id)

    def _piece_view(self, piece: Piece) -> dict[str, Any]:
        view = piece.to_dict()
        waybill = self.waybills.get(piece.waybill_id)
        view["waybill_code"] = waybill.code if waybill else None
        return view
