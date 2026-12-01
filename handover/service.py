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
import threading
from typing import Any, Callable, Optional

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
        self.receipts = MockReceiptGateway()
        # 货运财务台账（承运方/应付/调减/结算批次/模拟打款端）
        self.finance = FinanceLedger(clock=self._clock, currency=currency)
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
            "receipts": self.receipts.snapshot(),
            "finance": self.finance.snapshot(),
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
        self.receipts.restore(data.get("receipts", {}))
        self.finance.restore(data.get("finance", {}))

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
                         waybill_id: Optional[str] = None) -> Waybill:
        with self._lock:
            waybill_id = waybill_id or new_id("wb")
            self._get(self.stations, origin_station_id, "station")
            self._get(self.stations, destination_station_id, "station")
            if any(w.code == code for w in self.waybills.values()):
                raise ValidationError(f"运单号已存在: {code}", code="WAYBILL_CODE_DUPLICATE")
            waybill = Waybill(
                id=waybill_id, code=code,
                origin_station_id=origin_station_id,
                destination_station_id=destination_station_id,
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
                if piece.custody is Custody.DELIVERED:
                    # 已在原车完成交付的件不能换挂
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
                if piece.custody is Custody.DELIVERED:
                    # 终态件的交付补传：同车幂等受理；其它报告方一律冲突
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
                piece.custody = Custody.DELIVERED
                piece.delivered_station_id = destination_station_id
                piece.delivered_at = self._time()
                # 若还挂在未完结交接单上，交付后该件的换挂计划自然落空，
                # 但单据本身保持 OPEN 等待取消；交付事实不可被回写
                piece.active_doc_id = None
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
            outstanding = [p for p in pieces if p.custody is not Custody.DELIVERED]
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
        if piece.custody is Custody.DELIVERED:
            raise StateError(
                f"货件 {piece_id} 已完成最终交付，应付已产生，不能再登记约定运费",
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
