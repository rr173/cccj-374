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

    ON_CAR = "ON_CAR"            # 在某辆车上
    AT_STATION = "AT_STATION"    # 已卸入某中转站，等待上新车
    DELIVERED = "DELIVERED"      # 已在目的站完成最终交付（终态）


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


@dataclass
class Car:
    id: str
    code: str

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "code": self.code}


@dataclass
class Driver:
    id: str
    name: str
    car_id: Optional[str] = None  # 司机当前值乘的车

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "car_id": self.car_id}


@dataclass
class Station:
    id: str
    code: str

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "code": self.code}


@dataclass
class Waybill:
    """运单：跨车的物流合同，交付以其名下原始货件身份为准。"""

    id: str
    code: str
    origin_station_id: str
    destination_station_id: str
    piece_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "code": self.code,
            "origin_station_id": self.origin_station_id,
            "destination_station_id": self.destination_station_id,
            "piece_ids": list(self.piece_ids),
        }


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
        }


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
