"""目的站提货：站端提货启用、提货权转授/撤回、备货单与逐件提货凭证。

领域规则（需求逐条落地）：

* 货代可在**首件承运交付前**为运单启用站端提货并一次性登记初始收货人；
  启用后原承运交付照常确认并计费，货件进入目的站**待领库存**
  （``AWAITING_PICKUP``）；未启用的运单沿用原 ``DELIVERED`` 流程。
* 每件未交出的货在任一时刻只有一名有权提货的人。收货人可把自己当时
  有权领取的若干件转授给另一人，可再转授；每次转授指定截止时刻，
  对每一件货都不能越过转授人取得该件权利时的截止时刻。
* 一笔撤回只针对本人发出的一笔授权；撤回或到期使该授权下尚未交出的货
  失去下游权利，提货权回到最近仍有效的上级，已签收的件不受影响。
  有效期到截止时刻即结束，以服务端时钟为准。
* 站员按提货人建立本站备货单，整单成功或整单拒绝；同件不得同时出现在
  两张未处理完的备货单中。每批先由提货人确认、站员按同一备货单和同一
  清单交出，核对这批件仍在此单备货且提货权自备货以来连续有效，
  合格才整批记为已交出。
* 授权变化导致失权的备货件立即禁止交出（待退库），重新获得权利也不能
  恢复旧单资格，须实际退回后才能再次备货；同单权利未变的件仍可签收或退库。
  签收或退库后，该行的原确认不能再用于任何后续备货单。
* 签收凭证逐件开具，关联站点、提货人、货件、当时的授权来源与原承运交付回执。

并发安全由外层 :class:`handover.service.HandoverService` 的同一把重入锁保证；
本模块不自带锁，状态通过 ``snapshot``/``restore`` 持久化。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

from .errors import ConflictError, NotFoundError, StateError, ValidationError
from .models import Custody, new_id, now_ts


# 幂等记录的身份作用域
SCOPE_FORWARDER = "forwarder"
SCOPE_CONSIGNEE = "consignee"
SCOPE_STAFF = "staff"


class GrantKind(str, Enum):
    ROOT = "ROOT"                  # 启用站端提货时登记的初始收货人权利
    DELEGATION = "DELEGATION"      # 收货人转授产生的权利


class GrantStatus(str, Enum):
    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"


class PrepStatus(str, Enum):
    """备货单整体状态。"""

    OPEN = "OPEN"                  # 尚有未完结行
    COMPLETED = "COMPLETED"        # 全部行均已交出或退回


class LineStatus(str, Enum):
    """备货单行状态。"""

    PREPARED = "PREPARED"                # 已备货，等待提货人确认
    CONFIRMED = "CONFIRMED"              # 提货人已确认本批要领
    HANDED = "HANDED"                    # 已交出（终态）
    RETURNED = "RETURNED"                # 已实际退回库内（终态）
    PENDING_RETURN = "PENDING_RETURN"    # 失权待退库，禁止交出


# 行的终态：原确认不能再用于任何后续备货单
LINE_TERMINAL = (LineStatus.HANDED, LineStatus.RETURNED)
# 仍占用货件、未处理完的行状态
LINE_OPEN = (LineStatus.PREPARED, LineStatus.CONFIRMED, LineStatus.PENDING_RETURN)


@dataclass
class Forwarder:
    """货代：运单的办理方，站端提货由其启用。"""

    id: str
    code: str
    name: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "code": self.code, "name": self.name}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Forwarder":
        return cls(id=data["id"], code=data["code"], name=data.get("name"))


@dataclass
class Consignee:
    """收货方（提货人）。"""

    id: str
    code: str
    name: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "code": self.code, "name": self.name}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Consignee":
        return cls(id=data["id"], code=data["code"], name=data.get("name"))


@dataclass
class StationStaff:
    """目的站站员：归属固定站点。"""

    id: str
    code: str
    station_id: str
    name: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "code": self.code,
                "station_id": self.station_id, "name": self.name}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StationStaff":
        return cls(id=data["id"], code=data["code"],
                   station_id=data["station_id"], name=data.get("name"))


@dataclass
class PickupGrant:
    """一件货的一笔提货权（授权行）。

    同一笔转授（``auth_id`` 相同）对每件货各有一行；根授权在运单启用时
    按件建立。``parent_grant_id`` 串起权利来源链。
    """

    id: str
    auth_id: str
    kind: GrantKind
    piece_id: str
    waybill_id: str
    granter_id: str               # 根授权为货代，转授为发出授权的收货人
    grantee_id: str               # 取得权利的收货人
    parent_grant_id: Optional[str]
    deadline: Optional[float]     # 截止时刻（服务端时钟秒）；None 表示无截止
    created_at: float
    status: GrantStatus = GrantStatus.ACTIVE
    revoked_at: Optional[float] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "auth_id": self.auth_id, "kind": self.kind.value,
            "piece_id": self.piece_id, "waybill_id": self.waybill_id,
            "granter_id": self.granter_id, "grantee_id": self.grantee_id,
            "parent_grant_id": self.parent_grant_id,
            "deadline": self.deadline, "created_at": self.created_at,
            "status": self.status.value, "revoked_at": self.revoked_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PickupGrant":
        return cls(
            id=data["id"], auth_id=data["auth_id"], kind=GrantKind(data["kind"]),
            piece_id=data["piece_id"], waybill_id=data["waybill_id"],
            granter_id=data["granter_id"], grantee_id=data["grantee_id"],
            parent_grant_id=data.get("parent_grant_id"),
            deadline=data.get("deadline"), created_at=data["created_at"],
            status=GrantStatus(data.get("status", GrantStatus.ACTIVE.value)),
            revoked_at=data.get("revoked_at"),
        )


@dataclass
class PrepLine:
    """备货单内一行（一件货）。"""

    id: str
    order_id: str
    piece_id: str
    status: LineStatus
    prepared_at: float
    # 备货瞬间的权利快照：交出时须仍指向同一授权行（权利连续有效）
    grant_id: str
    consignee_id: str
    confirmation_id: Optional[str] = None
    confirmed_at: Optional[float] = None
    handed_at: Optional[float] = None
    returned_at: Optional[float] = None
    return_reason: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "order_id": self.order_id, "piece_id": self.piece_id,
            "status": self.status.value, "prepared_at": self.prepared_at,
            "grant_id": self.grant_id, "consignee_id": self.consignee_id,
            "confirmation_id": self.confirmation_id,
            "confirmed_at": self.confirmed_at, "handed_at": self.handed_at,
            "returned_at": self.returned_at, "return_reason": self.return_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PrepLine":
        return cls(
            id=data["id"], order_id=data["order_id"], piece_id=data["piece_id"],
            status=LineStatus(data["status"]),
            prepared_at=data["prepared_at"],
            grant_id=data["grant_id"], consignee_id=data["consignee_id"],
            confirmation_id=data.get("confirmation_id"),
            confirmed_at=data.get("confirmed_at"),
            handed_at=data.get("handed_at"),
            returned_at=data.get("returned_at"),
            return_reason=data.get("return_reason"),
        )


@dataclass
class PrepOrder:
    """站员按提货人建立的本站备货单。"""

    id: str
    order_no: str
    station_id: str
    staff_id: str
    consignee_id: str
    status: PrepStatus = PrepStatus.OPEN
    created_at: float = field(default_factory=now_ts)
    completed_at: Optional[float] = None
    line_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "order_no": self.order_no,
            "station_id": self.station_id, "staff_id": self.staff_id,
            "consignee_id": self.consignee_id, "status": self.status.value,
            "created_at": self.created_at, "completed_at": self.completed_at,
            "line_ids": list(self.line_ids),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PrepOrder":
        return cls(
            id=data["id"], order_no=data["order_no"],
            station_id=data["station_id"], staff_id=data["staff_id"],
            consignee_id=data["consignee_id"],
            status=PrepStatus(data.get("status", PrepStatus.OPEN.value)),
            created_at=data.get("created_at", now_ts()),
            completed_at=data.get("completed_at"),
            line_ids=list(data.get("line_ids", [])),
        )


@dataclass
class PickupConfirmation:
    """提货人对一张备货单的一次批次确认（先确认、后交出）。"""

    id: str
    order_id: str
    consignee_id: str
    piece_ids: list[str]
    op_no: str
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "order_id": self.order_id,
            "consignee_id": self.consignee_id,
            "piece_ids": list(self.piece_ids), "op_no": self.op_no,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PickupConfirmation":
        return cls(
            id=data["id"], order_id=data["order_id"],
            consignee_id=data["consignee_id"],
            piece_ids=list(data.get("piece_ids", [])),
            op_no=data["op_no"], created_at=data["created_at"],
        )


@dataclass
class PickupVoucher:
    """逐件提货凭证：交出时开具，全链路可追溯。"""

    voucher_no: str
    piece_id: str
    waybill_id: str
    station_id: str
    consignee_id: str
    grant_id: str                 # 交出时实际依据的授权行
    auth_id: str
    grant_chain: list[dict[str, Any]]   # 根授权 → 当前授权的完整来源快照
    delivery_receipt_no: str      # 原承运交付回执
    delivery_report_id: str
    order_id: str
    line_id: str
    handover_op_no: str
    issued_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "voucher_no": self.voucher_no, "piece_id": self.piece_id,
            "waybill_id": self.waybill_id, "station_id": self.station_id,
            "consignee_id": self.consignee_id, "grant_id": self.grant_id,
            "auth_id": self.auth_id,
            "grant_chain": [dict(g) for g in self.grant_chain],
            "delivery_receipt_no": self.delivery_receipt_no,
            "delivery_report_id": self.delivery_report_id,
            "order_id": self.order_id, "line_id": self.line_id,
            "handover_op_no": self.handover_op_no, "issued_at": self.issued_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PickupVoucher":
        return cls(
            voucher_no=data["voucher_no"], piece_id=data["piece_id"],
            waybill_id=data["waybill_id"], station_id=data["station_id"],
            consignee_id=data["consignee_id"], grant_id=data["grant_id"],
            auth_id=data["auth_id"],
            grant_chain=[dict(g) for g in data.get("grant_chain", [])],
            delivery_receipt_no=data["delivery_receipt_no"],
            delivery_report_id=data["delivery_report_id"],
            order_id=data["order_id"], line_id=data["line_id"],
            handover_op_no=data["handover_op_no"], issued_at=data["issued_at"],
        )


class PickupLedger:
    """目的站提货台账。

    持有授权链、备货单、确认与凭证；通过构造时注入的 ``pieces``/``waybills``
    字典与核心责任链共享实体，通过钩子追加责任事件、签发模拟回执。
    并发由外层服务锁保证。
    """

    def __init__(self, pieces: dict[str, Any], waybills: dict[str, Any],
                 stations: dict[str, Any],
                 clock: Callable[[], float] = now_ts) -> None:
        self._pieces = pieces
        self._waybills = waybills
        self._station_store = stations
        self._clock = clock
        # 事件钩子 (event_type, piece_id, detail)；回执钩子 (kind, reference, payload)
        self.event_hook: Optional[Callable[[str, str, dict[str, Any]], None]] = None
        self.receipt_hook: Optional[Callable[[str, str, dict[str, Any]], Any]] = None

        self.forwarders: dict[str, Forwarder] = {}
        self.consignees: dict[str, Consignee] = {}
        self.staffs: dict[str, StationStaff] = {}
        self.grants: dict[str, PickupGrant] = {}
        # piece_id -> 授权行 id 列表（按建立顺序，根在前）
        self.chains: dict[str, list[str]] = {}
        self.prep_orders: dict[str, PrepOrder] = {}
        self.prep_lines: dict[str, PrepLine] = {}
        self.confirmations: dict[str, PickupConfirmation] = {}
        self.vouchers: dict[str, PickupVoucher] = {}
        # 幂等："{scope}:{actor_id}:{op_no}" -> {"content", "response"}
        self._ops: dict[str, dict[str, Any]] = {}

    def _time(self) -> float:
        return self._clock()

    def _emit(self, event_type: str, piece_id: str, **detail: Any) -> None:
        if self.event_hook is not None:
            self.event_hook(event_type, piece_id, detail)

    def _issue_receipt(self, kind: str, reference: str,
                       payload: dict[str, Any]) -> Any:
        if self.receipt_hook is not None:
            return self.receipt_hook(kind, reference, payload)
        return None

    # ------------------------------------------------------------ 主数据

    def register_forwarder(self, code: str, name: Optional[str] = None,
                           forwarder_id: Optional[str] = None) -> Forwarder:
        self._require_code(code, "货代编码")
        if any(f.code == code for f in self.forwarders.values()):
            raise ValidationError(f"货代编码已存在: {code}",
                                  code="FORWARDER_CODE_DUPLICATE")
        forwarder = Forwarder(id=forwarder_id or new_id("fwd"),
                              code=code, name=name)
        self.forwarders[forwarder.id] = forwarder
        return forwarder

    def register_consignee(self, code: str, name: Optional[str] = None,
                           consignee_id: Optional[str] = None) -> Consignee:
        self._require_code(code, "收货人编码")
        if any(c.code == code for c in self.consignees.values()):
            raise ValidationError(f"收货人编码已存在: {code}",
                                  code="CONSIGNEE_CODE_DUPLICATE")
        consignee = Consignee(id=consignee_id or new_id("cse"),
                              code=code, name=name)
        self.consignees[consignee.id] = consignee
        return consignee

    def register_staff(self, code: str, station_id: str,
                       name: Optional[str] = None,
                       staff_id: Optional[str] = None) -> StationStaff:
        self._require_code(code, "站员编码")
        if station_id not in {s.id for s in self._stations()}:
            raise NotFoundError(f"站点不存在: {station_id}",
                                code="STATION_NOT_FOUND")
        if any(s.code == code for s in self.staffs.values()):
            raise ValidationError(f"站员编码已存在: {code}",
                                  code="STAFF_CODE_DUPLICATE")
        staff = StationStaff(id=staff_id or new_id("stf"), code=code,
                             station_id=station_id, name=name)
        self.staffs[staff.id] = staff
        return staff

    def _stations(self) -> list[Any]:
        # 站点主数据由核心服务注入
        return list(self._station_store.values())

    def require_forwarder(self, forwarder_id: str) -> Forwarder:
        obj = self.forwarders.get(forwarder_id)
        if obj is None:
            raise NotFoundError(f"货代不存在: {forwarder_id}",
                                code="FORWARDER_NOT_FOUND")
        return obj

    def require_consignee(self, consignee_id: str) -> Consignee:
        obj = self.consignees.get(consignee_id)
        if obj is None:
            raise NotFoundError(f"收货人不存在: {consignee_id}",
                                code="CONSIGNEE_NOT_FOUND")
        return obj

    def require_staff(self, staff_id: str) -> StationStaff:
        obj = self.staffs.get(staff_id)
        if obj is None:
            raise NotFoundError(f"站员不存在: {staff_id}",
                                code="STAFF_NOT_FOUND")
        return obj

    @staticmethod
    def _require_code(code: Any, label: str) -> None:
        if not code or not isinstance(code, str) or not code.strip():
            raise ValidationError(f"{label}必填", code="MISSING_FIELD",
                                  details={"field": "code"})

    # ------------------------------------------------------------ 幂等骨架

    @staticmethod
    def _require_op_no(op_no: Any) -> str:
        if not op_no or not isinstance(op_no, str) or not op_no.strip():
            raise ValidationError("op_no 必填，用于提货写入幂等识别",
                                  code="MISSING_FIELD",
                                  details={"field": "op_no"})
        return op_no

    def _idem_begin(self, scope: str, actor_id: str, op_no: Any,
                    content: dict[str, Any]) -> Optional[dict[str, Any]]:
        """命中幂等返回首次响应（带 replayed），否则返回 None。"""
        op_no = self._require_op_no(op_no)
        key = f"{scope}:{actor_id}:{op_no}"
        canonical = json.dumps(content, ensure_ascii=False, sort_keys=True)
        seen = self._ops.get(key)
        if seen is not None:
            if seen["content"] != canonical:
                raise ConflictError(
                    f"操作编号 {op_no} 已由 {scope} {actor_id} 用于其它内容",
                    code="PICKUP_OP_CONFLICT",
                    details={"op_no": op_no, "scope": scope,
                             "actor_id": actor_id})
            return {"replayed": True, **seen["response"]}
        # 暂存规范化内容，提交时落账（异常则不留痕）
        self._pending_key = key
        self._pending_canonical = canonical
        return None

    def _idem_commit(self, response: dict[str, Any]) -> None:
        self._ops[self._pending_key] = {
            "content": self._pending_canonical, "response": response}
        self._pending_key = ""
        self._pending_canonical = ""

    # ------------------------------------------------------------ 到期处理

    def _is_effective(self, grant: PickupGrant) -> bool:
        if grant.status is not GrantStatus.ACTIVE:
            return False
        return grant.deadline is None or self._time() < grant.deadline

    def sweep_expirations(self) -> list[str]:
        """把已到截止时刻的授权物化为失效，并修复权利指针、冻结相关备货行。

        返回受影响（发生状态变化）的货件 id 列表。只在写操作内调用。
        """
        now = self._time()
        affected: list[str] = []
        for grant in list(self.grants.values()):
            if grant.status is GrantStatus.ACTIVE and grant.deadline is not None \
                    and now >= grant.deadline:
                self._expire_grant(grant)
                affected.append(grant.piece_id)
        return affected

    def _expire_grant(self, grant: PickupGrant) -> None:
        """授权到期：下游授权一并失效，权利回到最近仍有效的上级。"""
        piece_id = grant.piece_id
        # 该授权及其下游全部置 EXPIRED
        invalidated: list[str] = []
        for gid in self.chains.get(piece_id, []):
            g = self.grants[gid]
            if g.status is GrantStatus.ACTIVE and self._descends_from(g, grant.id):
                g.status = GrantStatus.EXPIRED
                g.revoked_at = self._time()
                invalidated.append(g.id)
        self._restore_pointer(piece_id)
        self._lapse_open_lines(piece_id)
        self._emit("GRANT_EXPIRED", piece_id,
                   auth_id=grant.auth_id, expired_grant_ids=invalidated,
                   deadline=grant.deadline)

    def _descends_from(self, grant: PickupGrant, ancestor_id: str) -> bool:
        cur: Optional[PickupGrant] = grant
        while cur is not None:
            if cur.id == ancestor_id:
                return True
            cur = self.grants.get(cur.parent_grant_id) if cur.parent_grant_id else None
        return False

    def _restore_pointer(self, piece_id: str) -> None:
        """把货件的当前权利指针重定向到最近仍有效的上级授权。"""
        piece = self._pieces.get(piece_id)
        current_id = piece.active_grant_id if piece is not None else None
        cur = self.grants.get(current_id) if current_id else None
        while cur is not None and not self._is_effective(cur):
            cur = self.grants.get(cur.parent_grant_id) if cur.parent_grant_id else None
        if piece is not None:
            piece.active_grant_id = cur.id if cur is not None else None

    def _lapse_open_lines(self, piece_id: str) -> None:
        """权利变化导致失权：该件未完结备货行立即冻结为待退库，原确认作废。"""
        piece = self._pieces.get(piece_id)
        if piece is None or piece.active_prep_id is None:
            return
        order = self.prep_orders.get(piece.active_prep_id)
        if order is None:
            return
        for line_id in order.line_ids:
            line = self.prep_lines[line_id]
            if line.piece_id == piece_id and line.status in LINE_OPEN:
                line.status = LineStatus.PENDING_RETURN
                line.confirmation_id = None
                line.confirmed_at = None

    # ------------------------------------------------------------ 启用站端提货

    def enable_waybill_pickup(self, forwarder_id: str, waybill_id: str,
                              assignments: dict[str, str],
                              op_no: Any) -> dict[str, Any]:
        """货代在首件承运交付前启用站端提货，并逐件登记初始收货人。"""
        self.sweep_expirations()
        forwarder = self.require_forwarder(forwarder_id)
        waybill = self._waybills.get(waybill_id)
        if waybill is None:
            raise NotFoundError(f"运单不存在: {waybill_id}",
                                code="WAYBILL_NOT_FOUND")
        content = {"action": "enable_waybill_pickup", "waybill_id": waybill_id,
                   "assignments": dict(assignments)}
        replay = self._idem_begin(SCOPE_FORWARDER, forwarder.id, op_no, content)
        if replay is not None:
            return replay
        # 货代与运单对应关系核对
        if waybill.forwarder_id is not None \
                and waybill.forwarder_id != forwarder.id:
            raise ConflictError(
                f"运单 {waybill.code} 由货代 {waybill.forwarder_id} 办理，"
                f"货代 {forwarder.code} 无权操作",
                code="FORWARDER_WAYBILL_MISMATCH",
                details={"waybill_id": waybill_id,
                         "registered_forwarder_id": waybill.forwarder_id})
        if waybill.pickup_enabled:
            raise StateError(f"运单 {waybill.code} 已启用站端提货，不能重复启用",
                             code="PICKUP_ALREADY_ENABLED",
                             details={"waybill_id": waybill_id})
        if not waybill.piece_ids:
            raise ValidationError("运单下尚无货件，无法登记初始收货人",
                                  code="NO_PIECES")
        if set(assignments.keys()) != set(waybill.piece_ids):
            raise ValidationError(
                "启用时须一次性为运单下全部货件登记初始收货人",
                code="INITIAL_CONSIGNEE_MISMATCH",
                details={"waybill_piece_ids": list(waybill.piece_ids),
                         "assigned_piece_ids": list(assignments.keys())})
        # 首件承运交付前：任一货件已进入承运交付终态即拒绝
        for pid in waybill.piece_ids:
            piece = self._pieces[pid]
            if piece.custody in (Custody.DELIVERED, Custody.AWAITING_PICKUP,
                                 Custody.PICKED_UP):
                raise StateError(
                    f"货件 {pid} 已完成承运交付，不能再启用站端提货",
                    code="PICKUP_ENABLE_TOO_LATE",
                    details={"piece_id": pid,
                             "custody": piece.custody.value})
            consignee_id = assignments[pid]
            self.require_consignee(consignee_id)

        auth_id = new_id("auth")
        now = self._time()
        grant_views: list[dict[str, Any]] = []
        for pid in waybill.piece_ids:
            consignee_id = assignments[pid]
            grant = PickupGrant(
                id=new_id("grt"), auth_id=auth_id, kind=GrantKind.ROOT,
                piece_id=pid, waybill_id=waybill.id,
                granter_id=forwarder.id, grantee_id=consignee_id,
                parent_grant_id=None, deadline=None, created_at=now)
            self.grants[grant.id] = grant
            self.chains.setdefault(pid, []).append(grant.id)
            self._pieces[pid].active_grant_id = grant.id
            grant_views.append(self._grant_view(grant))
            self._emit("PICKUP_GRANTED", pid, auth_id=auth_id,
                       grant_id=grant.id, grantee_id=consignee_id,
                       kind=GrantKind.ROOT.value)
        waybill.forwarder_id = forwarder.id
        waybill.pickup_enabled = True
        waybill.pickup_enabled_at = now
        for pid in waybill.piece_ids:
            self._emit("PICKUP_ENABLED", pid, auth_id=auth_id,
                       forwarder_id=forwarder.id)
        response = {"waybill_id": waybill.id, "auth_id": auth_id,
                    "grants": grant_views}
        self._idem_commit(response)
        return response

    # ------------------------------------------------------------ 转授 / 撤回

    def delegate(self, consignee_id: str, piece_ids: list[str],
                 to_consignee_id: str, deadline: Any,
                 op_no: Any) -> dict[str, Any]:
        """收货人把自己当时有权领取的若干件转授给另一人（可再转授）。"""
        self.sweep_expirations()
        granter = self.require_consignee(consignee_id)
        grantee = self.require_consignee(to_consignee_id)
        if granter.id == grantee.id:
            raise ValidationError("不能把提货权转授给自己",
                                  code="SELF_DELEGATION")
        if not piece_ids or not isinstance(piece_ids, list):
            raise ValidationError("piece_ids 必须为非空数组")
        if len(set(piece_ids)) != len(piece_ids):
            raise ValidationError("转授清单内货件重复")
        deadline = self._validate_deadline(deadline)
        content = {"action": "delegate", "piece_ids": list(piece_ids),
                   "to_consignee_id": to_consignee_id, "deadline": deadline}
        replay = self._idem_begin(SCOPE_CONSIGNEE, granter.id, op_no, content)
        if replay is not None:
            return replay

        now = self._time()
        # 校验阶段：逐件核对转授人当前确实有权、未交出、截止时刻不越权
        parent_grants: dict[str, PickupGrant] = {}
        for pid in piece_ids:
            piece = self._pieces.get(pid)
            if piece is None:
                raise NotFoundError(f"货件不存在: {pid}", code="PIECE_NOT_FOUND")
            if piece.custody is Custody.PICKED_UP:
                raise ConflictError(f"货件 {pid} 已交出，不能再转授",
                                    code="PIECE_ALREADY_PICKED_UP",
                                    details={"piece_id": pid})
            holder_grant = self._effective_grant(pid)
            if holder_grant is None or holder_grant.grantee_id != granter.id:
                raise ConflictError(
                    f"收货人 {granter.code} 当前无权领取货件 {pid}",
                    code="NOT_RIGHT_HOLDER",
                    details={"piece_id": pid})
            if holder_grant.deadline is not None and deadline > holder_grant.deadline:
                raise StateError(
                    f"转授截止时刻 {deadline} 越过转授人取得该件权利的截止时刻 "
                    f"{holder_grant.deadline}",
                    code="DEADLINE_EXCEEDS_GRANT",
                    details={"piece_id": pid,
                             "granted_deadline": holder_grant.deadline,
                             "requested_deadline": deadline})
            parent_grants[pid] = holder_grant

        auth_id = new_id("auth")
        grant_views: list[dict[str, Any]] = []
        for pid in piece_ids:
            parent = parent_grants[pid]
            grant = PickupGrant(
                id=new_id("grt"), auth_id=auth_id, kind=GrantKind.DELEGATION,
                piece_id=pid, waybill_id=parent.waybill_id,
                granter_id=granter.id, grantee_id=grantee.id,
                parent_grant_id=parent.id, deadline=deadline, created_at=now)
            self.grants[grant.id] = grant
            self.chains.setdefault(pid, []).append(grant.id)
            piece = self._pieces[pid]
            piece.active_grant_id = grant.id
            # 授权变化：该件若在备货中，立即失权待退库
            self._lapse_open_lines(pid)
            grant_views.append(self._grant_view(grant))
            self._emit("PICKUP_GRANTED", pid, auth_id=auth_id,
                       grant_id=grant.id, parent_grant_id=parent.id,
                       grantee_id=grantee.id, deadline=deadline,
                       kind=GrantKind.DELEGATION.value)
        response = {"auth_id": auth_id, "grants": grant_views}
        self._idem_commit(response)
        return response

    def revoke(self, consignee_id: str, auth_id: str, op_no: Any) -> dict[str, Any]:
        """撤回本人发出的一笔授权（只针对该笔；下游权利一并失效）。"""
        self.sweep_expirations()
        consignee = self.require_consignee(consignee_id)
        content = {"action": "revoke", "auth_id": auth_id}
        replay = self._idem_begin(SCOPE_CONSIGNEE, consignee.id, op_no, content)
        if replay is not None:
            return replay

        group = [g for g in self.grants.values() if g.auth_id == auth_id]
        if not group:
            raise NotFoundError(f"授权不存在: {auth_id}", code="GRANT_NOT_FOUND")
        head = group[0]
        if head.kind is GrantKind.ROOT:
            raise StateError("初始收货登记不能撤回", code="ROOT_GRANT_NOT_REVOCABLE")
        if head.granter_id != consignee.id:
            raise ConflictError(
                f"授权 {auth_id} 由 {head.granter_id} 发出，收货人 {consignee.code} "
                f"无权撤回",
                code="GRANT_OWNER_MISMATCH",
                details={"auth_id": auth_id, "owner_id": head.granter_id})
        if head.status is not GrantStatus.ACTIVE:
            raise StateError(f"授权 {auth_id} 已 {head.status.value}，不能再撤回",
                             code="GRANT_NOT_ACTIVE",
                             details={"auth_id": auth_id,
                                      "status": head.status.value})

        now = self._time()
        affected_pieces: list[str] = []
        for grant in group:
            pid = grant.piece_id
            if grant.status is not GrantStatus.ACTIVE:
                continue
            # 直接授权与下游授权全部失效
            invalidated: list[str] = []
            for gid in self.chains.get(pid, []):
                g = self.grants[gid]
                if g.status is GrantStatus.ACTIVE and self._descends_from(g, grant.id):
                    g.status = GrantStatus.REVOKED
                    g.revoked_at = now
                    invalidated.append(g.id)
            self._restore_pointer(pid)
            self._lapse_open_lines(pid)
            affected_pieces.append(pid)
            self._emit("GRANT_REVOKED", pid, auth_id=auth_id,
                       revoked_grant_ids=invalidated)
        response = {"auth_id": auth_id, "revoked": True,
                    "affected_piece_ids": affected_pieces}
        self._idem_commit(response)
        return response

    def _validate_deadline(self, deadline: Any) -> float:
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
            raise ValidationError("deadline 必须为数值型 Unix 时刻（秒）",
                                  code="INVALID_DEADLINE",
                                  details={"deadline": deadline})
        deadline = float(deadline)
        if deadline <= self._time():
            raise StateError("截止时刻必须晚于当前服务端时刻",
                             code="DEADLINE_IN_PAST",
                             details={"deadline": deadline,
                                      "server_time": self._time()})
        return deadline

    # ------------------------------------------------------------ 备货单

    def create_prep_order(self, staff_id: str, consignee_id: str,
                          piece_ids: list[str], op_no: Any,
                          order_id: Optional[str] = None) -> dict[str, Any]:
        """站员按提货人建立本站备货单。整单成功或整单拒绝。"""
        self.sweep_expirations()
        staff = self.require_staff(staff_id)
        consignee = self.require_consignee(consignee_id)
        if not piece_ids or not isinstance(piece_ids, list):
            raise ValidationError("piece_ids 必须为非空数组")
        if len(set(piece_ids)) != len(piece_ids):
            raise ValidationError("备货单内货件重复")
        content = {"action": "create_prep_order",
                  "consignee_id": consignee_id, "piece_ids": list(piece_ids)}
        replay = self._idem_begin(SCOPE_STAFF, staff.id, op_no, content)
        if replay is not None:
            return replay

        # 校验阶段：全部通过才占用，保证整单原子
        now = self._time()
        planned: list[tuple[Any, PickupGrant]] = []
        for pid in piece_ids:
            piece = self._pieces.get(pid)
            if piece is None:
                raise NotFoundError(f"货件不存在: {pid}", code="PIECE_NOT_FOUND")
            # 必须已在本站待领库存
            if piece.custody is not Custody.AWAITING_PICKUP \
                    or piece.station_id != staff.station_id:
                raise ConflictError(
                    f"货件 {pid} 不在本站待领库存，不能备货",
                    code="PIECE_NOT_PICKABLE",
                    details={"piece_id": pid,
                             "custody": piece.custody.value,
                             "station_id": piece.station_id})
            # 同件不得同时出现在两张未处理完的备货单中
            if piece.active_prep_id is not None:
                raise ConflictError(
                    f"货件 {pid} 已在未处理完的备货单 {piece.active_prep_id} 中",
                    code="PIECE_ALREADY_PREPPED",
                    details={"piece_id": pid,
                             "prep_order_id": piece.active_prep_id})
            # 该提货人当前确实有权领取
            grant = self._effective_grant(pid)
            if grant is None or grant.grantee_id != consignee.id:
                raise ConflictError(
                    f"提货人 {consignee.code} 无权领取货件 {pid}",
                    code="NOT_RIGHT_HOLDER",
                    details={"piece_id": pid})
            planned.append((piece, grant))

        order = PrepOrder(
            id=order_id or new_id("po"),
            order_no=f"PO-{new_id('')[4:].upper()}",
            station_id=staff.station_id, staff_id=staff.id,
            consignee_id=consignee.id, created_at=now)
        self.prep_orders[order.id] = order
        line_views: list[dict[str, Any]] = []
        for piece, grant in planned:
            line = PrepLine(
                id=new_id("pol"), order_id=order.id, piece_id=piece.id,
                status=LineStatus.PREPARED, prepared_at=now,
                grant_id=grant.id, consignee_id=consignee.id)
            self.prep_lines[line.id] = line
            order.line_ids.append(line.id)
            piece.active_prep_id = order.id
            line_views.append(self._line_view(line))
            self._emit("PIECE_PREPPED", piece.id, order_id=order.id,
                       line_id=line.id, grant_id=grant.id,
                       consignee_id=consignee.id)
        response = {"order": self._order_view(order), "lines": line_views}
        self._idem_commit(response)
        return response

    def confirm_pickup(self, consignee_id: str, order_id: str,
                       piece_ids: list[str], op_no: Any) -> dict[str, Any]:
        """提货人先确认这次要领的件（同一备货单可分批确认）。"""
        self.sweep_expirations()
        consignee = self.require_consignee(consignee_id)
        order = self._require_order(order_id)
        if order.consignee_id != consignee.id:
            raise ConflictError(
                f"备货单 {order.order_no} 的提货人不是 {consignee.code}",
                code="CONSIGNEE_ORDER_MISMATCH",
                details={"order_id": order_id})
        if not piece_ids or not isinstance(piece_ids, list):
            raise ValidationError("piece_ids 必须为非空数组")
        if len(set(piece_ids)) != len(piece_ids):
            raise ValidationError("确认清单内货件重复")
        content = {"action": "confirm_pickup", "order_id": order_id,
                   "piece_ids": list(piece_ids)}
        replay = self._idem_begin(SCOPE_CONSIGNEE, consignee.id, op_no, content)
        if replay is not None:
            return replay

        lines_by_piece = {self.prep_lines[lid].piece_id: self.prep_lines[lid]
                          for lid in order.line_ids}
        for pid in piece_ids:
            line = lines_by_piece.get(pid)
            if line is None:
                raise ValidationError(
                    f"货件 {pid} 不属于备货单 {order.order_no}",
                    code="PIECE_NOT_IN_ORDER",
                    details={"piece_id": pid, "order_id": order_id})
            if line.status is LineStatus.PENDING_RETURN:
                raise ConflictError(
                    f"货件 {pid} 已失权待退库，不能确认领取",
                    code="LINE_PENDING_RETURN",
                    details={"piece_id": pid})
            if line.status in LINE_TERMINAL:
                raise StateError(
                    f"货件 {pid} 对应备货行已 {line.status.value}，不能再确认",
                    code="LINE_NOT_OPEN",
                    details={"piece_id": pid, "status": line.status.value})
            # 确认时仍须有权（权利连续有效才能确认）
            grant = self._effective_grant(pid)
            if grant is None or grant.id != line.grant_id:
                self._lapse_open_lines(pid)
                raise ConflictError(
                    f"货件 {pid} 提货权已变化，不能确认领取",
                    code="PICKUP_RIGHT_LAPSED",
                    details={"piece_id": pid})

        confirmation = PickupConfirmation(
            id=new_id("cnf"), order_id=order.id, consignee_id=consignee.id,
            piece_ids=list(piece_ids), op_no=op_no, created_at=self._time())
        self.confirmations[confirmation.id] = confirmation
        for pid in piece_ids:
            line = lines_by_piece[pid]
            line.status = LineStatus.CONFIRMED
            line.confirmation_id = confirmation.id
            line.confirmed_at = confirmation.created_at
            self._emit("PICKUP_CONFIRMED", pid, order_id=order.id,
                       confirmation_id=confirmation.id)
        response = {"confirmation": confirmation.to_dict()}
        self._idem_commit(response)
        return response

    def handover(self, staff_id: str, order_id: str, confirmation_id: str,
                 op_no: Any) -> dict[str, Any]:
        """站员按同一备货单和同一确认清单交出；整批核对、整批记为已交出。"""
        self.sweep_expirations()
        staff = self.require_staff(staff_id)
        order = self._require_order(order_id)
        if order.station_id != staff.station_id:
            raise ConflictError(
                f"站员 {staff.code} 不属于备货单 {order.order_no} 的站点",
                code="STAFF_STATION_MISMATCH",
                details={"order_id": order_id})
        # 操作编号幂等先于深层业务校验：同号改内容一律报冲突（即使引用实体不存在）
        content = {"action": "handover", "order_id": order_id,
                   "confirmation_id": confirmation_id}
        replay = self._idem_begin(SCOPE_STAFF, staff.id, op_no, content)
        if replay is not None:
            return replay
        confirmation = self.confirmations.get(confirmation_id)
        if confirmation is None:
            raise NotFoundError(f"提货确认不存在: {confirmation_id}",
                                code="CONFIRMATION_NOT_FOUND")
        if confirmation.order_id != order.id:
            raise ValidationError(
                f"确认 {confirmation_id} 不属于备货单 {order.order_no}",
                code="CONFIRMATION_ORDER_MISMATCH")

        lines_by_piece = {self.prep_lines[lid].piece_id: self.prep_lines[lid]
                          for lid in order.line_ids}
        # 校验阶段：这批件仍在此单备货、确认匹配且权利自备货以来连续有效
        for pid in confirmation.piece_ids:
            line = lines_by_piece.get(pid)
            if line is None:
                raise ValidationError(
                    f"货件 {pid} 不属于备货单 {order.order_no}",
                    code="PIECE_NOT_IN_ORDER",
                    details={"piece_id": pid, "order_id": order_id})
            # 先核对权利连续有效：失权立即冻结并整批拒绝（即使行已被标待退库）
            grant = self._effective_grant(pid)
            if grant is None or grant.id != line.grant_id \
                    or grant.grantee_id != order.consignee_id:
                self._lapse_open_lines(pid)
                raise ConflictError(
                    f"货件 {pid} 提货权自备货以来发生变化，禁止交出",
                    code="PICKUP_RIGHT_LAPSED",
                    details={"piece_id": pid})
            if line.confirmation_id != confirmation.id \
                    or line.status is not LineStatus.CONFIRMED:
                # 签收或退库后原确认不能再用于交出
                raise ConflictError(
                    f"货件 {pid} 的确认 {confirmation_id} 已失效或行状态为 "
                    f"{line.status.value}",
                    code="CONFIRMATION_NOT_USABLE",
                    details={"piece_id": pid, "line_status": line.status.value})
            piece = self._pieces[pid]
            if piece.delivery_receipt_no is None:
                raise StateError(
                    f"货件 {pid} 缺少原承运交付回执，不能开具提货凭证",
                    code="DELIVERY_RECEIPT_MISSING",
                    details={"piece_id": pid})

        # 提交阶段：整批交出，逐件开具凭证
        vouchers: list[dict[str, Any]] = []
        now = self._time()
        for pid in confirmation.piece_ids:
            line = lines_by_piece[pid]
            piece = self._pieces[pid]
            grant = self.grants[line.grant_id]
            chain = self.grant_chain_snapshot(pid, grant.id)
            receipt = self._issue_receipt(
                "PICKUP", pid,
                {"order_id": order.id, "confirmation_id": confirmation.id,
                 "op_no": op_no, "grant_id": grant.id})
            voucher = PickupVoucher(
                voucher_no=getattr(receipt, "receipt_no",
                                   f"PVC-{new_id('')[4:].upper()}"),
                piece_id=pid, waybill_id=piece.waybill_id,
                station_id=order.station_id, consignee_id=order.consignee_id,
                grant_id=grant.id, auth_id=grant.auth_id, grant_chain=chain,
                delivery_receipt_no=piece.delivery_receipt_no,
                delivery_report_id=self._delivery_report_id(piece),
                order_id=order.id, line_id=line.id,
                handover_op_no=op_no, issued_at=now)
            self.vouchers[voucher.voucher_no] = voucher
            line.status = LineStatus.HANDED
            line.handed_at = now
            piece.custody = Custody.PICKED_UP
            piece.active_prep_id = None
            self._emit("PIECE_HANDED", pid, order_id=order.id,
                       line_id=line.id, voucher_no=voucher.voucher_no,
                       grant_id=grant.id, consignee_id=order.consignee_id)
            vouchers.append(voucher.to_dict())
        self._maybe_complete_order(order)
        response = {"order_id": order.id,
                    "confirmation_id": confirmation.id,
                    "handed_piece_ids": list(confirmation.piece_ids),
                    "vouchers": vouchers}
        self._idem_commit(response)
        return response

    def return_pieces(self, staff_id: str, order_id: str, piece_ids: list[str],
                      op_no: Any, reason: Optional[str] = None) -> dict[str, Any]:
        """站员把备货件实际退回库内（含失权待退库件与权利未变件）。"""
        self.sweep_expirations()
        staff = self.require_staff(staff_id)
        order = self._require_order(order_id)
        if order.station_id != staff.station_id:
            raise ConflictError(
                f"站员 {staff.code} 不属于备货单 {order.order_no} 的站点",
                code="STAFF_STATION_MISMATCH",
                details={"order_id": order_id})
        if not piece_ids or not isinstance(piece_ids, list):
            raise ValidationError("piece_ids 必须为非空数组")
        if len(set(piece_ids)) != len(piece_ids):
            raise ValidationError("退库清单内货件重复")
        content = {"action": "return_pieces", "order_id": order_id,
                   "piece_ids": list(piece_ids), "reason": reason}
        replay = self._idem_begin(SCOPE_STAFF, staff.id, op_no, content)
        if replay is not None:
            return replay

        lines_by_piece = {self.prep_lines[lid].piece_id: self.prep_lines[lid]
                          for lid in order.line_ids}
        for pid in piece_ids:
            line = lines_by_piece.get(pid)
            if line is None:
                raise ValidationError(
                    f"货件 {pid} 不属于备货单 {order.order_no}",
                    code="PIECE_NOT_IN_ORDER",
                    details={"piece_id": pid, "order_id": order_id})
            if line.status in LINE_TERMINAL:
                raise StateError(
                    f"货件 {pid} 对应备货行已 {line.status.value}，不能再退库",
                    code="LINE_NOT_OPEN",
                    details={"piece_id": pid, "status": line.status.value})

        now = self._time()
        for pid in piece_ids:
            line = lines_by_piece[pid]
            piece = self._pieces[pid]
            line.status = LineStatus.RETURNED
            line.returned_at = now
            line.return_reason = reason
            # 原确认作废：该行的确认不能再用于任何后续交出
            line.confirmation_id = None
            line.confirmed_at = None
            piece.active_prep_id = None
            self._emit("PIECE_RETURNED", pid, order_id=order.id,
                       line_id=line.id, reason=reason)
        self._maybe_complete_order(order)
        response = {"order_id": order.id,
                    "returned_piece_ids": list(piece_ids)}
        self._idem_commit(response)
        return response

    def _maybe_complete_order(self, order: PrepOrder) -> None:
        if order.status is PrepStatus.COMPLETED:
            return
        if all(self.prep_lines[lid].status in LINE_TERMINAL
               for lid in order.line_ids):
            order.status = PrepStatus.COMPLETED
            order.completed_at = self._time()

    # ------------------------------------------------------------ 权利解析

    def _effective_grant(self, piece_id: str) -> Optional[PickupGrant]:
        """当前对该件有效的最深授权行（按服务端时钟判定到期）。"""
        piece = self._pieces.get(piece_id)
        if piece is None:
            return None
        cur = self.grants.get(piece.active_grant_id) \
            if piece.active_grant_id else None
        while cur is not None and not self._is_effective(cur):
            cur = self.grants.get(cur.parent_grant_id) if cur.parent_grant_id else None
        return cur

    def current_holder(self, piece_id: str) -> Optional[str]:
        grant = self._effective_grant(piece_id)
        return grant.grantee_id if grant is not None else None

    def grant_chain_snapshot(self, piece_id: str,
                             grant_id: Optional[str] = None
                             ) -> list[dict[str, Any]]:
        """根授权 → 指定授权（默认当前有效授权）的完整来源快照。"""
        target_id = grant_id
        if target_id is None:
            g = self._effective_grant(piece_id)
            target_id = g.id if g is not None else None
        chain: list[PickupGrant] = []
        cur = self.grants.get(target_id) if target_id else None
        while cur is not None:
            chain.append(cur)
            cur = self.grants.get(cur.parent_grant_id) if cur.parent_grant_id else None
        chain.reverse()
        return [self._grant_view(g) for g in chain]

    def _delivery_report_id(self, piece: Any) -> str:
        # 原承运交付的 report_id（交付提交时登记在货件上）
        return piece.delivery_report_id or ""

    # ------------------------------------------------------------ 查询

    def _require_order(self, order_id: str) -> PrepOrder:
        order = self.prep_orders.get(order_id)
        if order is None:
            raise NotFoundError(f"备货单不存在: {order_id}",
                                code="PREP_ORDER_NOT_FOUND")
        return order

    def station_inventory(self, station_id: str) -> dict[str, Any]:
        """本站待领库存与备货进度（站员视角）。"""
        self.sweep_expirations()
        awaiting = [p for p in self._pieces.values()
                    if p.custody is Custody.AWAITING_PICKUP
                    and p.station_id == station_id]
        picked_up = [p for p in self._pieces.values()
                     if p.custody is Custody.PICKED_UP
                     and p.delivered_station_id == station_id]
        rows: list[dict[str, Any]] = []
        prepped = pending_return = in_inventory = 0
        for piece in awaiting:
            holder = self.current_holder(piece.id)
            line = self._open_line(piece.id)
            state = "IN_STOCK"
            if line is not None:
                if line.status is LineStatus.PENDING_RETURN:
                    state = "PENDING_RETURN"
                    pending_return += 1
                else:
                    state = "PREPPED"
                    prepped += 1
            else:
                in_inventory += 1
            rows.append({
                "piece_id": piece.id, "waybill_id": piece.waybill_id,
                "seal_no": piece.seal_no, "state": state,
                "holder_consignee_id": holder,
                "prep_order_id": piece.active_prep_id,
                "line_status": line.status.value if line else None,
            })
        orders = [self._order_view(o) for o in self.prep_orders.values()
                  if o.station_id == station_id]
        return {
            "station_id": station_id,
            "awaiting_count": len(awaiting),
            "in_stock_count": in_inventory,
            "prepped_count": prepped,
            "pending_return_count": pending_return,
            "picked_up_count": len(picked_up),
            "pieces": rows,
            "prep_orders": orders,
        }

    def _open_line(self, piece_id: str) -> Optional[PrepLine]:
        piece = self._pieces.get(piece_id)
        if piece is None or piece.active_prep_id is None:
            return None
        order = self.prep_orders.get(piece.active_prep_id)
        if order is None:
            return None
        for lid in order.line_ids:
            line = self.prep_lines[lid]
            if line.piece_id == piece_id and line.status not in LINE_TERMINAL:
                return line
        return None

    def consignee_pieces(self, consignee_id: str) -> dict[str, Any]:
        """收货方查询本人当前有权领取的件。"""
        self.require_consignee(consignee_id)
        self.sweep_expirations()
        rows = []
        for piece in self._pieces.values():
            if piece.custody is Custody.PICKED_UP:
                continue
            grant = self._effective_grant(piece.id)
            if grant is not None and grant.grantee_id == consignee_id:
                line = self._open_line(piece.id)
                rows.append({
                    "piece_id": piece.id, "waybill_id": piece.waybill_id,
                    "seal_no": piece.seal_no, "custody": piece.custody.value,
                    "station_id": piece.station_id,
                    "grant_id": grant.id, "auth_id": grant.auth_id,
                    "deadline": grant.deadline,
                    "prep_order_id": piece.active_prep_id,
                    "line_status": line.status.value if line else None,
                })
        return {"consignee_id": consignee_id, "count": len(rows), "pieces": rows}

    def consignee_orders(self, consignee_id: str) -> dict[str, Any]:
        self.require_consignee(consignee_id)
        orders = [self._order_view(o) for o in self.prep_orders.values()
                  if o.consignee_id == consignee_id]
        return {"consignee_id": consignee_id, "count": len(orders),
                "prep_orders": orders}

    def consignee_vouchers(self, consignee_id: str) -> dict[str, Any]:
        self.require_consignee(consignee_id)
        vouchers = [v.to_dict() for v in self.vouchers.values()
                    if v.consignee_id == consignee_id]
        return {"consignee_id": consignee_id, "count": len(vouchers),
                "vouchers": vouchers}

    def get_order_view(self, order_id: str) -> dict[str, Any]:
        return self._order_view(self._require_order(order_id))

    def get_voucher(self, voucher_no: str) -> dict[str, Any]:
        voucher = self.vouchers.get(voucher_no)
        if voucher is None:
            raise NotFoundError(f"提货凭证不存在: {voucher_no}",
                                code="VOUCHER_NOT_FOUND")
        return voucher.to_dict()

    def station_vouchers(self, station_id: str) -> dict[str, Any]:
        vouchers = [v.to_dict() for v in self.vouchers.values()
                    if v.station_id == station_id]
        return {"station_id": station_id, "count": len(vouchers),
                "vouchers": vouchers}

    def piece_pickup_view(self, piece_id: str) -> dict[str, Any]:
        piece = self._pieces.get(piece_id)
        if piece is None:
            raise NotFoundError(f"货件不存在: {piece_id}", code="PIECE_NOT_FOUND")
        self.sweep_expirations()
        grant = self._effective_grant(piece.id)
        chain = self.grant_chain_snapshot(piece.id)
        line = self._open_line(piece.id)
        voucher = next((v.to_dict() for v in self.vouchers.values()
                        if v.piece_id == piece_id), None)
        return {
            "piece_id": piece.id, "custody": piece.custody.value,
            "station_id": piece.station_id,
            "current_holder_consignee_id": (
                grant.grantee_id if grant is not None else None),
            "active_grant_id": piece.active_grant_id,
            "grant_chain": chain,
            "prep_order_id": piece.active_prep_id,
            "line_status": line.status.value if line else None,
            "delivery_receipt_no": piece.delivery_receipt_no,
            "voucher": voucher,
        }

    def server_time(self) -> dict[str, Any]:
        return {"server_time": self._time()}

    # ------------------------------------------------------------ 视图

    def _grant_view(self, grant: PickupGrant) -> dict[str, Any]:
        view = grant.to_dict()
        view["effective"] = self._is_effective(grant)
        return view

    def _line_view(self, line: PrepLine) -> dict[str, Any]:
        return line.to_dict()

    def _order_view(self, order: PrepOrder) -> dict[str, Any]:
        view = order.to_dict()
        view["lines"] = [self.prep_lines[lid].to_dict()
                         for lid in order.line_ids]
        return view

    # ------------------------------------------------------------ 持久化

    def snapshot(self) -> dict[str, Any]:
        return {
            "forwarders": [f.to_dict() for f in self.forwarders.values()],
            "consignees": [c.to_dict() for c in self.consignees.values()],
            "staffs": [s.to_dict() for s in self.staffs.values()],
            "grants": [g.to_dict() for g in self.grants.values()],
            "chains": {pid: list(ids) for pid, ids in self.chains.items()},
            "prep_orders": [o.to_dict() for o in self.prep_orders.values()],
            "prep_lines": [l.to_dict() for l in self.prep_lines.values()],
            "confirmations": [c.to_dict() for c in self.confirmations.values()],
            "vouchers": [v.to_dict() for v in self.vouchers.values()],
            "ops": self._ops,
        }

    def restore(self, data: dict[str, Any]) -> None:
        self.forwarders = {f["id"]: Forwarder.from_dict(f)
                           for f in data.get("forwarders", [])}
        self.consignees = {c["id"]: Consignee.from_dict(c)
                           for c in data.get("consignees", [])}
        self.staffs = {s["id"]: StationStaff.from_dict(s)
                       for s in data.get("staffs", [])}
        self.grants = {g["id"]: PickupGrant.from_dict(g)
                       for g in data.get("grants", [])}
        self.chains = {pid: list(ids)
                       for pid, ids in data.get("chains", {}).items()}
        self.prep_orders = {o["id"]: PrepOrder.from_dict(o)
                            for o in data.get("prep_orders", [])}
        self.prep_lines = {l["id"]: PrepLine.from_dict(l)
                           for l in data.get("prep_lines", [])}
        self.confirmations = {c["id"]: PickupConfirmation.from_dict(c)
                              for c in data.get("confirmations", [])}
        self.vouchers = {v["voucher_no"]: PickupVoucher.from_dict(v)
                         for v in data.get("vouchers", [])}
        self._ops = dict(data.get("ops", {}))
        self._pending_key = ""
        self._pending_canonical = ""
