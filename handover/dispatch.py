"""调度订舱：点到点车次、订舱路线规划与自动改签。

设计要点：

* 营业时刻为整数分钟、单调不减；每次调度写入都携带操作编号与营业时刻，
  同号同内容重送返回原结果，同号不同内容冲突。
* 车次生命周期：``SCHEDULED → DEPARTED → ARRIVED``；发车前可改发到时间或
  取消（``CANCELLED``）。已发出、实际在途与到站记录继续有效，不可改。
* 订舱 = 一件无未完结交接单的站内待装货件 + 最晚到达时刻（含等号），
  目的站取自运单；确认时一次性占住全程每段一个位置，无解则保持待安排，
  补开车次后可为同一订舱重试（保留原时限与受理顺序）。
* 路线选择：最早到达 → 段数最少 → 车次编号序列字典序；换车至少留
  ``TRANSFER_MINUTES`` 分钟；未来车次须尚未发车且计划出发不早于当前营业时刻。
* 营业时刻或车次状态变化使未走路线失效时：仍可执行的订舱保留原位置，
  受影响件释放全部未发车占位，按原受理顺序从实际所在站或在途车次到站点
  改订；改订须一次占齐余程，无解则待安排，不留半条路线的占位。

本模块只放纯数据与纯函数（路线搜索）；状态编排都在
:class:`handover.service.HandoverService` 内，由同一把重入锁保证原子性。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Optional

#: 换车至少留 15 分钟
TRANSFER_MINUTES = 15


class TrainStatus(str, Enum):
    SCHEDULED = "SCHEDULED"    # 已公布，尚未发车
    DEPARTED = "DEPARTED"      # 已确认发车（在途）
    ARRIVED = "ARRIVED"        # 已确认到站
    CANCELLED = "CANCELLED"    # 发车前取消（终态）


class LegStatus(str, Enum):
    PLANNED = "PLANNED"        # 占位中，车次未发车
    BOARDED = "BOARDED"        # 货件已实际装走，车次在途
    DONE = "DONE"              # 该段已实际走完
    RELEASED = "RELEASED"      # 改签释放的占位（仅留痕）


class BookingStatus(str, Enum):
    SCHEDULED = "SCHEDULED"      # 已占齐全程每段位置
    UNSCHEDULED = "UNSCHEDULED"  # 待安排：暂无可行路线，可补开车次后重试
    FULFILLED = "FULFILLED"      # 已实际到达目的站（留车上等原交付操作确认）


@dataclass
class Train:
    """点到点车次。"""

    id: str
    train_no: str                 # 车次编号（唯一）
    car_id: str                   # 担当车辆
    origin_station_id: str
    dest_station_id: str
    planned_departure: int        # 预计发车（整数分钟，营业时刻）
    planned_arrival: int          # 预计到达
    capacity: int                 # 容量（以件计）
    status: TrainStatus = TrainStatus.SCHEDULED
    actual_departure: Optional[int] = None
    actual_arrival: Optional[int] = None
    # 实际发车清单：确认发车时冻结（None=未发车；空列表=空车发出），
    # 任何后来的操作都不能改动
    manifest: Optional[list[str]] = None
    cancelled_at: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "train_no": self.train_no,
            "car_id": self.car_id,
            "origin_station_id": self.origin_station_id,
            "dest_station_id": self.dest_station_id,
            "planned_departure": self.planned_departure,
            "planned_arrival": self.planned_arrival,
            "capacity": self.capacity,
            "status": self.status.value,
            "actual_departure": self.actual_departure,
            "actual_arrival": self.actual_arrival,
            "manifest": list(self.manifest) if self.manifest is not None else None,
            "cancelled_at": self.cancelled_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Train":
        return cls(
            id=data["id"], train_no=data["train_no"], car_id=data["car_id"],
            origin_station_id=data["origin_station_id"],
            dest_station_id=data["dest_station_id"],
            planned_departure=data["planned_departure"],
            planned_arrival=data["planned_arrival"],
            capacity=data["capacity"],
            status=TrainStatus(data["status"]),
            actual_departure=data.get("actual_departure"),
            actual_arrival=data.get("actual_arrival"),
            manifest=(list(data["manifest"]) if data.get("manifest") is not None
                    else None),
            cancelled_at=data.get("cancelled_at"),
        )


@dataclass
class BookingLeg:
    """订舱路线的一段（追加写；状态随事实推进）。"""

    seq: int
    train_id: str
    origin_station_id: str
    dest_station_id: str
    status: LegStatus = LegStatus.PLANNED

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "train_id": self.train_id,
            "origin_station_id": self.origin_station_id,
            "dest_station_id": self.dest_station_id,
            "status": self.status.value,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BookingLeg":
        return cls(
            seq=data["seq"], train_id=data["train_id"],
            origin_station_id=data["origin_station_id"],
            dest_station_id=data["dest_station_id"],
            status=LegStatus(data["status"]),
        )


@dataclass
class Booking:
    """订舱：一件货从受理站到运单目的站的全程占位计划。"""

    id: str
    piece_id: str
    origin_station_id: str        # 受理时货件所在站
    dest_station_id: str          # 目的站（取自运单）
    latest_arrival: int           # 最晚到达时刻（含等号）
    accept_seq: int               # 受理顺序（改签按此顺序）
    status: BookingStatus = BookingStatus.UNSCHEDULED
    legs: list[BookingLeg] = field(default_factory=list)
    created_business_time: int = 0

    def planned_legs(self) -> list[BookingLeg]:
        return sorted((l for l in self.legs if l.status is LegStatus.PLANNED),
                      key=lambda l: l.seq)

    def boarded_legs(self) -> list[BookingLeg]:
        return sorted((l for l in self.legs if l.status is LegStatus.BOARDED),
                      key=lambda l: l.seq)

    def next_leg(self) -> Optional[BookingLeg]:
        """下一段未走占位（PLANNED 中序号最小者）。"""
        planned = self.planned_legs()
        return planned[0] if planned else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "piece_id": self.piece_id,
            "origin_station_id": self.origin_station_id,
            "dest_station_id": self.dest_station_id,
            "latest_arrival": self.latest_arrival,
            "accept_seq": self.accept_seq,
            "status": self.status.value,
            "legs": [l.to_dict() for l in self.legs],
            "created_business_time": self.created_business_time,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Booking":
        return cls(
            id=data["id"], piece_id=data["piece_id"],
            origin_station_id=data["origin_station_id"],
            dest_station_id=data["dest_station_id"],
            latest_arrival=data["latest_arrival"],
            accept_seq=data["accept_seq"],
            status=BookingStatus(data["status"]),
            legs=[BookingLeg.from_dict(l) for l in data.get("legs", [])],
            created_business_time=data.get("created_business_time", 0),
        )


def find_route(trains: Iterable[Train], occupancy: dict[str, int],
               from_station_id: str, earliest_departure: int,
               dest_station_id: str, latest_arrival: int,
               transfer_minutes: int = TRANSFER_MINUTES
               ) -> Optional[list[Train]]:
    """在所有可行路线中选最优：最早到达 → 段数最少 → 车次编号序列字典序。

    * 仅使用尚未发车（``SCHEDULED``）且计划出发不早于 ``earliest_departure``
      的车次；
    * 换车至少留 ``transfer_minutes`` 分钟；
    * 到达时限含等号（末段计划到达 <= ``latest_arrival``）；
    * 每段车次剩余容量须 >= 1（``occupancy`` 为该车次当前占位数）。

    返回按乘行顺序排列的车次列表；无可行路线返回 ``None``。
    """
    if from_station_id == dest_station_id:
        return None
    candidates = [t for t in trains if t.status is TrainStatus.SCHEDULED]
    best: Optional[list[Train]] = None
    best_key: Optional[tuple] = None

    def route_key(route: list[Train]) -> tuple:
        return (route[-1].planned_arrival, len(route),
                tuple(t.train_no for t in route))

    def dfs(station_id: str, earliest: int, visited: set[str],
            route: list[Train]) -> None:
        nonlocal best, best_key
        for train in candidates:
            if train.origin_station_id != station_id:
                continue
            if train.dest_station_id in visited:
                continue
            if any(t.id == train.id for t in route):
                continue
            if train.planned_departure < earliest:
                continue
            if train.planned_arrival > latest_arrival:
                # 时刻单调递增，中段已晚于时限则末段必然更晚
                continue
            if occupancy.get(train.id, 0) >= train.capacity:
                continue
            new_route = route + [train]
            if train.dest_station_id == dest_station_id:
                key = route_key(new_route)
                if best_key is None or key < best_key:
                    best, best_key = new_route, key
                continue
            dfs(train.dest_station_id,
                train.planned_arrival + transfer_minutes,
                visited | {train.dest_station_id}, new_route)

    dfs(from_station_id, earliest_departure, {from_station_id}, [])
    return best
