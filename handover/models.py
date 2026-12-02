"""领域模型与枚举。

设计要点：
* 货件（:class:`Piece`）是责任链的最小单位，封签号随原始身份不变；
  一张运单由若干货件组成，交付与换挂都按货件逐件判定。
* 货件只有三种保管状态：在车上 / 在站内 / 已交付。已交付为终态。
* 交接单（:class:`HandoverDoc`）是一次换挂计划，条目逐件推进，
  允许只完成一部分后取消。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def now_ts() -> float:
    return time.time()


class Custody(str, Enum):
    """货件保管状态。"""

    ON_CAR = "ON_CAR"                       # 在某辆车上
    AT_STATION = "AT_STATION"               # 已卸入某中转站，等待上新车
    DELIVERED = "DELIVERED"                 # 已在目的站完成最终交付（终态，未启用站端提货的运单）
    AWAITING_PICKUP = "AWAITING_PICKUP"     # 承运方已交到目的站，入待领库存等提货人领取
    PICKED_UP = "PICKED_UP"                 # 提货凭证已开、货件已交出（终态）


class DocStatus(str, Enum):
    OPEN = "OPEN"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


class PlanStatus(str, Enum):
    """交接单内单个条目的推进状态。"""

    PLANNED = "PLANNED"          # 计划中，货件尚未因本单卸下
    UNLOADED = "UNLOADED"        # 已卸到站端，未确认上新车
    LOADED = "LOADED"            # 已装入新车
    CANCELLED = "CANCELLED"      # 单据取消时未完成的条目


class EventType(str, Enum):
    PIECE_REGISTERED = "PIECE_REGISTERED"
    PICKED_UP = "PICKED_UP"
    UNLOADED = "UNLOADED"
    LOADED = "LOADED"
    DELIVERED = "DELIVERED"
    DOC_CREATED = "DOC_CREATED"
    DOC_CANCELLED = "DOC_CANCELLED"
    DOC_COMPLETED = "DOC_COMPLETED"
    # 调度订舱
    BOOKING_CREATED = "BOOKING_CREATED"          # 订舱确认（已占齐全程）
    BOOKING_REBOOKED = "BOOKING_REBOOKED"        # 自动改签成功
    BOOKING_PENDING = "BOOKING_PENDING"          # 无可行路线，待安排
    BOARDED_TRAIN = "BOARDED_TRAIN"              # 确认发车，货件装走在途
    ALIGHTED_TRAIN = "ALIGHTED_TRAIN"            # 中转站到站，入站待装
    ARRIVED_AT_DESTINATION = "ARRIVED_AT_DESTINATION"  # 到目的站，留车上等交付
    # 目的站提货
    PICKUP_ENABLED = "PICKUP_ENABLED"            # 运单启用站端提货，登记初始收货人
    PICKUP_GRANTED = "PICKUP_GRANTED"            # 提货权转授（含初始登记）
    GRANT_REVOKED = "GRANT_REVOKED"              # 一笔授权被撤回
    GRANT_EXPIRED = "GRANT_EXPIRED"              # 授权到截止时刻自然失效
    PIECE_PREPPED = "PIECE_PREPPED"              # 货件进入备货单
    PICKUP_CONFIRMED = "PICKUP_CONFIRMED"        # 提货人确认本批要领的件
    PIECE_HANDED = "PIECE_HANDED"                # 货件交出，开具逐件提货凭证
    PIECE_RETURNED = "PIECE_RETURNED"            # 备货件被站员实际退回库内


@dataclass
class Car:
    id: str
    code: str
    # 交付前可为车辆登记承运方；有约定运费的货件按交付时载车的承运方计费
    carrier_id: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "code": self.code, "carrier_id": self.carrier_id}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Car":
        return cls(id=data["id"], code=data["code"],
                   carrier_id=data.get("carrier_id"))


@dataclass
class Driver:
    id: str
    name: str
    car_id: Optional[str] = None  # 司机当前值乘的车

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "car_id": self.car_id}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Driver":
        return cls(id=data["id"], name=data["name"], car_id=data.get("car_id"))


@dataclass
class Station:
    id: str
    code: str

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "code": self.code}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Station":
        return cls(id=data["id"], code=data["code"])


@dataclass
class Waybill:
    """运单：跨车的物流合同，交付以其名下原始货件身份为准。"""

    id: str
    code: str
    origin_station_id: str
    destination_station_id: str
    piece_ids: list[str] = field(default_factory=list)
    # 办理该运单的货代（站端提货启用的身份依据）
    forwarder_id: Optional[str] = None
    # 是否启用目的站站端提货：首件承运交付前由货代启用
    pickup_enabled: bool = False
    pickup_enabled_at: Optional[float] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "code": self.code,
            "origin_station_id": self.origin_station_id,
            "destination_station_id": self.destination_station_id,
            "piece_ids": list(self.piece_ids),
            "forwarder_id": self.forwarder_id,
            "pickup_enabled": self.pickup_enabled,
            "pickup_enabled_at": self.pickup_enabled_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Waybill":
        return cls(
            id=data["id"], code=data["code"],
            origin_station_id=data["origin_station_id"],
            destination_station_id=data["destination_station_id"],
            piece_ids=list(data.get("piece_ids", [])),
            forwarder_id=data.get("forwarder_id"),
            pickup_enabled=data.get("pickup_enabled", False),
            pickup_enabled_at=data.get("pickup_enabled_at"),
        )


@dataclass
class Piece:
    """带封签的原始货件——责任链与交付判定的最小单位。"""

    id: str
    waybill_id: str
    seal_no: str
    custody: Custody
    car_id: Optional[str] = None
    station_id: Optional[str] = None
    delivered_station_id: Optional[str] = None
    delivered_at: Optional[float] = None
    # 货件当前挂在哪个未完结交接单上（同一时刻至多一个）
    active_doc_id: Optional[str] = None
    created_at: float = field(default_factory=now_ts)
    # 约定运费（整数分，单一币种由服务级配置保证）；交付前登记
    agreed_freight: Optional[int] = None
    # ---- 调度订舱 ----
    # 办理中的订舱（同一时刻至多一个；交付时清除）
    active_booking_id: Optional[str] = None
    # 当前随车车次（确认发车时登记；中转下车或交付时清除）
    on_train_id: Optional[str] = None
    # 实际到达本站的营业时刻（分钟）：接续须再等至少 15 分钟；非随车到站为 None
    station_available_at: Optional[int] = None
    # 已实际走完的车次（追加写）：train_id/train_no/发到站/实际发到时刻
    train_rides: list[dict[str, Any]] = field(default_factory=list)
    # ---- 目的站提货 ----
    # 当前提货权所依据的授权行（PickupGrant.id）；为 None 表示当前无人有权
    active_grant_id: Optional[str] = None
    # 当前所在未处理完的备货单（同一时刻至多一张）
    active_prep_id: Optional[str] = None
    # 承运交付回执编号（提货凭证须关联原承运交付回执）
    delivery_receipt_no: Optional[str] = None
    # 承运交付报告编号（提货凭证留档）
    delivery_report_id: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "waybill_id": self.waybill_id,
            "seal_no": self.seal_no,
            "custody": self.custody.value,
            "car_id": self.car_id,
            "station_id": self.station_id,
            "delivered_station_id": self.delivered_station_id,
            "delivered_at": self.delivered_at,
            "active_doc_id": self.active_doc_id,
            "created_at": self.created_at,
            "agreed_freight": self.agreed_freight,
            "active_booking_id": self.active_booking_id,
            "on_train_id": self.on_train_id,
            "station_available_at": self.station_available_at,
            "train_rides": [dict(r) for r in self.train_rides],
            "active_grant_id": self.active_grant_id,
            "active_prep_id": self.active_prep_id,
            "delivery_receipt_no": self.delivery_receipt_no,
            "delivery_report_id": self.delivery_report_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Piece":
        return cls(
            id=data["id"], waybill_id=data["waybill_id"], seal_no=data["seal_no"],
            custody=Custody(data["custody"]),
            car_id=data.get("car_id"), station_id=data.get("station_id"),
            delivered_station_id=data.get("delivered_station_id"),
            delivered_at=data.get("delivered_at"),
            active_doc_id=data.get("active_doc_id"),
            created_at=data.get("created_at", now_ts()),
            agreed_freight=data.get("agreed_freight"),
            active_booking_id=data.get("active_booking_id"),
            on_train_id=data.get("on_train_id"),
            station_available_at=data.get("station_available_at"),
            train_rides=[dict(r) for r in data.get("train_rides", [])],
            active_grant_id=data.get("active_grant_id"),
            active_prep_id=data.get("active_prep_id"),
            delivery_receipt_no=data.get("delivery_receipt_no"),
            delivery_report_id=data.get("delivery_report_id"),
        )


@dataclass
class HandoverItem:
    piece_id: str
    status: PlanStatus = PlanStatus.PLANNED
    unloaded_at: Optional[float] = None
    unload_report_id: Optional[str] = None
    loaded_at: Optional[float] = None
    load_report_id: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "piece_id": self.piece_id,
            "status": self.status.value,
            "unloaded_at": self.unloaded_at,
            "unload_report_id": self.unload_report_id,
            "loaded_at": self.loaded_at,
            "load_report_id": self.load_report_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HandoverItem":
        return cls(
            piece_id=data["piece_id"], status=PlanStatus(data["status"]),
            unloaded_at=data.get("unloaded_at"),
            unload_report_id=data.get("unload_report_id"),
            loaded_at=data.get("loaded_at"),
            load_report_id=data.get("load_report_id"),
        )


@dataclass
class HandoverDoc:
    """编组交接单：旧车 → 新车（或站端 → 新车）的逐件换装计划。"""

    id: str
    doc_no: str
    station_id: str
    from_car_id: Optional[str]          # None 表示站端待装货件发起的装车单
    to_car_id: str
    status: DocStatus = DocStatus.OPEN
    items: dict[str, HandoverItem] = field(default_factory=dict)
    issued_to_driver_id: Optional[str] = None
    pickup_at: Optional[float] = None
    created_at: float = field(default_factory=now_ts)
    completed_at: Optional[float] = None
    cancelled_at: Optional[float] = None
    cancel_reason: Optional[str] = None

    @property
    def is_car_sourced(self) -> bool:
        return self.from_car_id is not None

    def ordered_items(self) -> list[HandoverItem]:
        return list(self.items.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "doc_no": self.doc_no,
            "station_id": self.station_id,
            "from_car_id": self.from_car_id,
            "to_car_id": self.to_car_id,
            "status": self.status.value,
            "issued_to_driver_id": self.issued_to_driver_id,
            "pickup_at": self.pickup_at,
            "created_at": self.created_at,
            "completed_at": self.completed_at,
            "cancelled_at": self.cancelled_at,
            "cancel_reason": self.cancel_reason,
            "items": [it.to_dict() for it in self.ordered_items()],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HandoverDoc":
        doc = cls(
            id=data["id"], doc_no=data["doc_no"], station_id=data["station_id"],
            from_car_id=data.get("from_car_id"), to_car_id=data["to_car_id"],
            status=DocStatus(data["status"]),
            issued_to_driver_id=data.get("issued_to_driver_id"),
            pickup_at=data.get("pickup_at"),
            created_at=data.get("created_at", now_ts()),
            completed_at=data.get("completed_at"),
            cancelled_at=data.get("cancelled_at"),
            cancel_reason=data.get("cancel_reason"),
        )
        doc.items = {it["piece_id"]: HandoverItem.from_dict(it)
                     for it in data.get("items", [])}
        return doc


@dataclass
class CustodyEvent:
    """货件保管责任链上的事实事件（追加写，不可变）。"""

    id: str
    event_type: EventType
    piece_id: str
    at: float
    station_id: Optional[str] = None
    car_id: Optional[str] = None
    from_car_id: Optional[str] = None
    to_car_id: Optional[str] = None
    doc_id: Optional[str] = None
    report_id: Optional[str] = None
    driver_id: Optional[str] = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "event_type": self.event_type.value,
            "piece_id": self.piece_id,
            "at": self.at,
            "station_id": self.station_id,
            "car_id": self.car_id,
            "from_car_id": self.from_car_id,
            "to_car_id": self.to_car_id,
            "doc_id": self.doc_id,
            "report_id": self.report_id,
            "driver_id": self.driver_id,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CustodyEvent":
        return cls(
            id=data["id"], event_type=EventType(data["event_type"]),
            piece_id=data["piece_id"], at=data["at"],
            station_id=data.get("station_id"), car_id=data.get("car_id"),
            from_car_id=data.get("from_car_id"), to_car_id=data.get("to_car_id"),
            doc_id=data.get("doc_id"), report_id=data.get("report_id"),
            driver_id=data.get("driver_id"),
            detail=dict(data.get("detail", {})),
        )
