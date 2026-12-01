"""货运财务：承运方、应付、争议调减、结算批次与抵扣。

需求逐条落地：

* 最终交付后才产生应付：有约定运费的货件按交付时实际载车登记的承运方计费，
  每件最多一笔应付，重复回执不重复计费（见 ``create_payable``）。
* 争议调减：交付后凭争议处理编号调减，每次指定减免金额，累计不超过约定运费；
  同编号同内容重送返回原结果，同编号改内容返回冲突；调减可发生在打款前、
  待结果期间或已打款后，交付事实始终有效（见 ``reduce_freight``）。
* 结算：按承运方发起，取当时全部未付款，优先抵扣同一承运方的多付款，
  双方各按最终交付的接受顺序（同次交付按货件 ID 排序，即应付序号 seq）使用；
  抵扣后仍有剩余未付款才发起一笔打款；没有未付款不生成批次；
  全额抵扣直接结清、无需打款（见 ``initiate_settlement``）。
* 批次：同一承运方一次只允许一个未决打款批次；批次发起时冻结每件打款金额
  及抵扣双方和金额；等待期间的新交付/调减进入后续结算，不改变在途批次；
  打款成功按原批次明细入账，失败则打款和抵扣均不入账
  （见 ``apply_payment_result`` / ``collect_payment_result``）。
* 发起请求使用业务编号幂等：重复发起返回原批次或原处理结果，编号不得换用。

金额一律为整数分，单一币种由服务级配置保证（默认 CNY）。
本模块不自带锁：并发安全由外层 HandoverService 的同一把重入锁保证。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

from .errors import ConflictError, NotFoundError, StateError, ValidationError
from .models import new_id, now_ts
from .payments import FAILURE, SUCCESS, MockPaymentGateway


def require_positive_cents(value: Any, field_name: str = "amount") -> int:
    """金额必须为正整数（单位：分）。注意 JSON true/false 会被 Python 当成 int。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValidationError(
            f"{field_name} 必须为正整数（单位：分）", code="INVALID_AMOUNT",
            details={"field": field_name, "value": value})
    return value


class BatchStatus(str, Enum):
    PENDING_PAYMENT = "PENDING_PAYMENT"  # 已发起打款，等待结果（未决）
    PAID = "PAID"                        # 打款成功，打款与抵扣均已入账
    FAILED = "FAILED"                    # 打款失败，打款与抵扣均未入账
    SETTLED = "SETTLED"                  # 全额抵扣直接结清，无打款


@dataclass
class Carrier:
    """承运方：运费的结算对象，登记在车辆上。"""

    id: str
    code: str
    name: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "code": self.code, "name": self.name}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Carrier":
        return cls(id=data["id"], code=data["code"], name=data.get("name"))


@dataclass
class Reduction:
    """一次争议调减（挂在应付下的明细行）。"""

    dispute_no: str
    amount: int
    at: float

    def to_dict(self) -> dict[str, Any]:
        return {"dispute_no": self.dispute_no, "amount": self.amount, "at": self.at}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Reduction":
        return cls(dispute_no=data["dispute_no"], amount=data["amount"],
                   at=data["at"])


@dataclass
class Payable:
    """一件货的一笔应付（每件最多一笔，交付时产生）。

    * ``adjusted`` = 约定运费 − 累计调减（调减后的运费）；
    * ``outstanding`` = adjusted − 已结算金额；>0 为未付款，<0 为多付款。
    """

    piece_id: str
    carrier_id: str
    currency: str
    agreed_amount: int
    seq: int                       # 计费序号：最终交付接受顺序，同次交付按货件 ID 排序
    delivery_report_id: str
    created_at: float
    reduced_total: int = 0         # 累计调减金额
    settled_amount: int = 0        # 已结算金额（打款入账增加、抵扣双方同步增减）
    reductions: list[Reduction] = field(default_factory=list)

    @property
    def adjusted(self) -> int:
        return self.agreed_amount - self.reduced_total

    @property
    def outstanding(self) -> int:
        return self.adjusted - self.settled_amount

    def to_dict(self) -> dict[str, Any]:
        return {
            "piece_id": self.piece_id,
            "carrier_id": self.carrier_id,
            "currency": self.currency,
            "agreed_amount": self.agreed_amount,
            "seq": self.seq,
            "delivery_report_id": self.delivery_report_id,
            "created_at": self.created_at,
            "reduced_total": self.reduced_total,
            "settled_amount": self.settled_amount,
            "reductions": [r.to_dict() for r in self.reductions],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Payable":
        return cls(
            piece_id=data["piece_id"], carrier_id=data["carrier_id"],
            currency=data["currency"], agreed_amount=data["agreed_amount"],
            seq=data["seq"], delivery_report_id=data["delivery_report_id"],
            created_at=data["created_at"],
            reduced_total=data.get("reduced_total", 0),
            settled_amount=data.get("settled_amount", 0),
            reductions=[Reduction.from_dict(r)
                        for r in data.get("reductions", [])],
        )


@dataclass
class Dispute:
    """争议处理编号登记（幂等键）：同编号同内容重送返回原结果。"""

    dispute_no: str
    piece_id: str
    amount: int
    at: float

    def to_dict(self) -> dict[str, Any]:
        return {"dispute_no": self.dispute_no, "piece_id": self.piece_id,
                "amount": self.amount, "at": self.at}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Dispute":
        return cls(dispute_no=data["dispute_no"], piece_id=data["piece_id"],
                   amount=data["amount"], at=data["at"])


@dataclass
class OffsetLine:
    """一笔抵扣：多付款一方为未付款一方抵账（同一承运方内）。"""

    unpaid_piece_id: str
    overpaid_piece_id: str
    amount: int

    def to_dict(self) -> dict[str, Any]:
        return {"unpaid_piece_id": self.unpaid_piece_id,
                "overpaid_piece_id": self.overpaid_piece_id,
                "amount": self.amount}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "OffsetLine":
        return cls(unpaid_piece_id=data["unpaid_piece_id"],
                   overpaid_piece_id=data["overpaid_piece_id"],
                   amount=data["amount"])


@dataclass
class PaymentLine:
    """一笔打款明细：批次发起时冻结的每件打款金额。"""

    piece_id: str
    amount: int

    def to_dict(self) -> dict[str, Any]:
        return {"piece_id": self.piece_id, "amount": self.amount}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PaymentLine":
        return cls(piece_id=data["piece_id"], amount=data["amount"])


@dataclass
class SettlementBatch:
    """一次结算批次：发起时冻结打款明细与抵扣明细。"""

    id: str
    batch_no: str                  # 打款端按此编号确定结果
    carrier_id: str
    status: BatchStatus
    payments: list[PaymentLine]    # 抵扣后剩余未付款的逐件打款明细
    offsets: list[OffsetLine]      # 未付款 ↔ 多付款的抵扣明细
    total_payment: int             # 本批打款总额
    created_at: float
    finalized_at: Optional[float] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "batch_no": self.batch_no,
            "carrier_id": self.carrier_id,
            "status": self.status.value,
            "payments": [p.to_dict() for p in self.payments],
            "offsets": [o.to_dict() for o in self.offsets],
            "total_payment": self.total_payment,
            "created_at": self.created_at,
            "finalized_at": self.finalized_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SettlementBatch":
        return cls(
            id=data["id"], batch_no=data["batch_no"],
            carrier_id=data["carrier_id"],
            status=BatchStatus(data["status"]),
            payments=[PaymentLine.from_dict(p) for p in data.get("payments", [])],
            offsets=[OffsetLine.from_dict(o) for o in data.get("offsets", [])],
            total_payment=data["total_payment"],
            created_at=data["created_at"],
            finalized_at=data.get("finalized_at"),
        )


class FinanceLedger:
    """财务台账：应付、调减、结算批次、模拟打款端。

    并发安全由外层服务锁保证；状态通过 ``snapshot``/``restore`` 持久化。
    """

    def __init__(self, clock: Callable[[], float] = now_ts,
                 currency: str = "CNY") -> None:
        self._clock = clock
        self.currency = currency
        self.carriers: dict[str, Carrier] = {}
        self.payables: dict[str, Payable] = {}        # piece_id -> Payable（每件一笔）
        self.disputes: dict[str, Dispute] = {}        # dispute_no -> Dispute
        self.batches: dict[str, SettlementBatch] = {}
        # request_no -> {"carrier_id", "result"}：发起结算的业务编号幂等
        self._settlement_requests: dict[str, dict[str, Any]] = {}
        self._seq = 0  # 应付计费序号（最终交付接受顺序）
        self.payments = MockPaymentGateway()

    # ------------------------------------------------------------ 承运方

    def register_carrier(self, code: str, name: Optional[str] = None,
                         carrier_id: Optional[str] = None) -> Carrier:
        if not code or not str(code).strip():
            raise ValidationError("承运方编码必填", code="MISSING_FIELD",
                                  details={"field": "code"})
        if any(c.code == code for c in self.carriers.values()):
            raise ValidationError(f"承运方编码已存在: {code}",
                                  code="CARRIER_CODE_DUPLICATE")
        carrier = Carrier(id=carrier_id or new_id("carr"), code=code, name=name)
        self.carriers[carrier.id] = carrier
        return carrier

    def require_carrier(self, carrier_id: str) -> Carrier:
        carrier = self.carriers.get(carrier_id)
        if carrier is None:
            raise NotFoundError(f"承运方不存在: {carrier_id}",
                                code="CARRIER_NOT_FOUND")
        return carrier

    # ------------------------------------------------------------ 应付产生

    def create_payable(self, piece_id: str, carrier_id: str, amount: int,
                       report_id: str) -> Payable:
        """最终交付时为有约定运费的货件计费。每件最多一笔，重复回执不重复计费。"""
        existing = self.payables.get(piece_id)
        if existing is not None:
            return existing
        self._seq += 1
        payable = Payable(
            piece_id=piece_id, carrier_id=carrier_id, currency=self.currency,
            agreed_amount=amount, seq=self._seq,
            delivery_report_id=report_id, created_at=self._clock())
        self.payables[piece_id] = payable
        return payable

    # ------------------------------------------------------------ 争议调减

    def reduce_freight(self, dispute_no: str, piece_id: str,
                       amount: Any) -> dict[str, Any]:
        """凭争议处理编号调减该件运费；可发生在打款前/待结果期间/已打款后。"""
        if not dispute_no or not isinstance(dispute_no, str) \
                or not dispute_no.strip():
            raise ValidationError("dispute_no 必填，用于争议调减幂等识别",
                                  code="MISSING_FIELD",
                                  details={"field": "dispute_no"})
        amount = require_positive_cents(amount)
        seen = self.disputes.get(dispute_no)
        if seen is not None:
            if seen.piece_id != piece_id or seen.amount != amount:
                raise ConflictError(
                    f"争议处理编号 {dispute_no} 已用于其它内容，不得改内容重送",
                    code="DISPUTE_CONFLICT",
                    details={"dispute_no": dispute_no,
                             "recorded": seen.to_dict()})
            return {"replayed": True, "dispute": seen.to_dict(),
                    "payable": self.payable_view(piece_id)}
        payable = self.payables.get(piece_id)
        if payable is None:
            raise NotFoundError(
                f"货件 {piece_id} 尚未产生应付（未交付或未登记约定运费），不能调减",
                code="PAYABLE_NOT_FOUND",
                details={"piece_id": piece_id})
        if payable.reduced_total + amount > payable.agreed_amount:
            raise StateError(
                f"累计调减 {payable.reduced_total + amount} 超过约定运费 "
                f"{payable.agreed_amount}",
                code="REDUCTION_EXCEEDS_AGREED",
                details={"piece_id": piece_id,
                         "agreed_amount": payable.agreed_amount,
                         "reduced_total": payable.reduced_total,
                         "requested": amount})
        payable.reduced_total += amount
        reduction = Reduction(dispute_no=dispute_no, amount=amount,
                              at=self._clock())
        payable.reductions.append(reduction)
        dispute = Dispute(dispute_no=dispute_no, piece_id=piece_id,
                          amount=amount, at=reduction.at)
        self.disputes[dispute_no] = dispute
        return {"dispute": dispute.to_dict(),
                "payable": self.payable_view(piece_id)}

    # ------------------------------------------------------------ 结算

    def initiate_settlement(self, carrier_id: str,
                            request_no: str) -> dict[str, Any]:
        """按承运方发起结算：未付款优先抵扣多付款，剩余才打款。"""
        if not request_no or not isinstance(request_no, str) \
                or not request_no.strip():
            raise ValidationError("request_no 必填，用于结算发起幂等识别",
                                  code="MISSING_FIELD",
                                  details={"field": "request_no"})
        carrier = self.require_carrier(carrier_id)
        seen = self._settlement_requests.get(request_no)
        if seen is not None:
            if seen["carrier_id"] != carrier_id:
                raise ConflictError(
                    f"结算业务编号 {request_no} 已用于承运方 "
                    f"{seen['carrier_id']}，编号不得换用",
                    code="SETTLEMENT_REQUEST_CONFLICT",
                    details={"request_no": request_no,
                             "original_carrier_id": seen["carrier_id"]})
            return {"replayed": True, **seen["result"]}
        pending = [b for b in self.batches.values()
                   if b.carrier_id == carrier_id
                   and b.status is BatchStatus.PENDING_PAYMENT]
        if pending:
            raise ConflictError(
                f"承运方 {carrier.code} 存在未决打款批次 "
                f"{pending[0].batch_no}，同一承运方一次只允许一个",
                code="CARRIER_BATCH_PENDING",
                details={"batch_id": pending[0].id,
                         "batch_no": pending[0].batch_no})

        own = [p for p in self.payables.values() if p.carrier_id == carrier_id]
        # 双方各按最终交付接受顺序（seq）使用
        unpaid = sorted((p for p in own if p.outstanding > 0),
                        key=lambda p: p.seq)
        if not unpaid:
            # 没有未付款时不生成批次
            result = {"created": False, "reason": "NO_UNPAID",
                      "carrier_id": carrier_id}
            self._settlement_requests[request_no] = {
                "carrier_id": carrier_id, "result": result}
            return result
        overpaid = sorted((p for p in own if p.outstanding < 0),
                          key=lambda p: p.seq)

        # 双指针抵扣：未付款队首 ↔ 多付款队首，各按交付接受顺序消耗
        offsets: list[OffsetLine] = []
        up = [[p.piece_id, p.outstanding] for p in unpaid]
        op = [[p.piece_id, -p.outstanding] for p in overpaid]
        i = j = 0
        while i < len(up) and j < len(op):
            amount = min(up[i][1], op[j][1])
            offsets.append(OffsetLine(unpaid_piece_id=up[i][0],
                                      overpaid_piece_id=op[j][0],
                                      amount=amount))
            up[i][1] -= amount
            op[j][1] -= amount
            if up[i][1] == 0:
                i += 1
            if op[j][1] == 0:
                j += 1
        # 抵扣后仍有剩余未付款才发起打款
        payments = [PaymentLine(piece_id=pid, amount=amt)
                    for pid, amt in up if amt > 0]
        total = sum(line.amount for line in payments)

        batch = SettlementBatch(
            id=new_id("batch"), batch_no=f"PB-{new_id('')[4:].upper()}",
            carrier_id=carrier_id,
            status=BatchStatus.PENDING_PAYMENT if total > 0
            else BatchStatus.SETTLED,
            payments=payments, offsets=offsets, total_payment=total,
            created_at=self._clock())
        self.batches[batch.id] = batch
        if total > 0:
            # 发起一笔打款（模拟打款端按批次编号幂等，不会重复打款）
            self.payments.request_payment(batch.batch_no, total,
                                          at=self._clock())
        else:
            # 全额抵扣：直接结清本批，抵扣立即入账，无需打款
            self._book_offsets(batch)
            batch.finalized_at = self._clock()
        result = {"created": True, "batch": batch.to_dict()}
        self._settlement_requests[request_no] = {
            "carrier_id": carrier_id, "result": result}
        return result

    # ------------------------------------------------------------ 打款结果

    def apply_payment_result(self, batch_id: str,
                             result: str) -> dict[str, Any]:
        """模拟打款结果送达（回调通道）。以打款端已确定的结果为准核对。"""
        batch = self.require_batch(batch_id)
        if result not in (SUCCESS, FAILURE):
            raise ValidationError("result 必须为 success 或 failure",
                                  code="INVALID_RESULT",
                                  details={"result": result})
        if batch.status is BatchStatus.SETTLED:
            raise StateError("该批次为全额抵扣结清，没有打款可回执",
                             code="BATCH_HAS_NO_PAYMENT",
                             details={"batch_id": batch.id})
        record = self.payments.get_record(batch.batch_no)
        outcome = record.get("outcome") if record else None
        if outcome is None:
            raise StateError(
                "模拟打款端尚未确定该批次结果，请先在打款端按批次编号登记",
                code="PAYMENT_OUTCOME_UNKNOWN",
                details={"batch_no": batch.batch_no})
        if outcome != result:
            raise ConflictError(
                f"送达的结果 {result} 与打款端已确定的结果 {outcome} 矛盾，不予覆盖",
                code="PAYMENT_RESULT_CONFLICT",
                details={"batch_no": batch.batch_no, "recorded": outcome,
                         "delivered": result})
        if batch.status is BatchStatus.PENDING_PAYMENT:
            self._finalize(batch, result)
            return {"batch": batch.to_dict(), "booked": result == SUCCESS}
        # 已终态：同一结果重复送达 → 幂等返回原状态，不重复入账
        return {"batch": batch.to_dict(), "replayed": True}

    def collect_payment_result(self, batch_id: str) -> dict[str, Any]:
        """主动向模拟打款端查询结果并收尾。

        用于结果通知丢失、或服务重启恢复（打款端已确定、结算尚未入账）的场景。
        """
        batch = self.require_batch(batch_id)
        if batch.status is not BatchStatus.PENDING_PAYMENT:
            return {"batch": batch.to_dict(), "collected": False}
        record = self.payments.get_record(batch.batch_no)
        outcome = record.get("outcome") if record else None
        if outcome is None:
            return {"batch": batch.to_dict(), "collected": False}
        self._finalize(batch, outcome)
        return {"batch": batch.to_dict(), "collected": True}

    def _finalize(self, batch: SettlementBatch, outcome: str) -> None:
        """按原批次明细收尾：成功才入账（打款+抵扣），失败均不入账。"""
        if outcome == SUCCESS:
            self._book_offsets(batch)
            for line in batch.payments:
                self.payables[line.piece_id].settled_amount += line.amount
            batch.status = BatchStatus.PAID
        else:
            batch.status = BatchStatus.FAILED
        batch.finalized_at = self._clock()

    def _book_offsets(self, batch: SettlementBatch) -> None:
        """每次抵扣同步计入两件货的结算金额：
        增加未付款一方的已结算金额、减少多付款一方的已结算金额。"""
        for off in batch.offsets:
            self.payables[off.unpaid_piece_id].settled_amount += off.amount
            self.payables[off.overpaid_piece_id].settled_amount -= off.amount

    # ------------------------------------------------------------ 查询

    def require_batch(self, batch_id: str) -> SettlementBatch:
        batch = self.batches.get(batch_id)
        if batch is None:
            raise NotFoundError(f"结算批次不存在: {batch_id}",
                                code="BATCH_NOT_FOUND")
        return batch

    def payable_view(self, piece_id: str) -> dict[str, Any]:
        payable = self.payables.get(piece_id)
        if payable is None:
            raise NotFoundError(
                f"货件 {piece_id} 没有应付记录（未交付或未登记约定运费）",
                code="PAYABLE_NOT_FOUND",
                details={"piece_id": piece_id})
        return self._payable_dict(payable)

    def _payable_dict(self, p: Payable) -> dict[str, Any]:
        outstanding = p.outstanding
        return {
            "piece_id": p.piece_id,
            "carrier_id": p.carrier_id,
            "currency": p.currency,
            "agreed_amount": p.agreed_amount,
            "reduced_total": p.reduced_total,
            "adjusted_amount": p.adjusted,
            "settled_amount": p.settled_amount,
            "outstanding": outstanding,
            "unpaid": max(0, outstanding),
            "overpaid": max(0, -outstanding),
            "seq": p.seq,
            "delivery_report_id": p.delivery_report_id,
            "created_at": p.created_at,
            "reductions": [r.to_dict() for r in p.reductions],
        }

    def carrier_payables(self, carrier_id: str) -> dict[str, Any]:
        carrier = self.require_carrier(carrier_id)
        own = sorted((p for p in self.payables.values()
                      if p.carrier_id == carrier_id), key=lambda p: p.seq)
        return {
            "carrier": carrier.to_dict(),
            "count": len(own),
            "total_unpaid": sum(max(0, p.outstanding) for p in own),
            "total_overpaid": sum(max(0, -p.outstanding) for p in own),
            "payables": [self._payable_dict(p) for p in own],
        }

    def carrier_summary(self, carrier_id: str) -> dict[str, Any]:
        carrier = self.require_carrier(carrier_id)
        own = [p for p in self.payables.values()
               if p.carrier_id == carrier_id]
        pending = [b for b in self.batches.values()
                   if b.carrier_id == carrier_id
                   and b.status is BatchStatus.PENDING_PAYMENT]
        return {
            "carrier": carrier.to_dict(),
            "currency": self.currency,
            "payable_count": len(own),
            "total_unpaid": sum(max(0, p.outstanding) for p in own),
            "total_overpaid": sum(max(0, -p.outstanding) for p in own),
            "pending_batch_ids": [b.id for b in pending],
        }

    def list_batches(self, carrier_id: str) -> dict[str, Any]:
        self.require_carrier(carrier_id)
        batches = sorted((b for b in self.batches.values()
                          if b.carrier_id == carrier_id),
                         key=lambda b: b.created_at)
        return {"carrier_id": carrier_id,
                "batches": [b.to_dict() for b in batches]}

    # ------------------------------------------------------------ 持久化

    def snapshot(self) -> dict[str, Any]:
        return {
            "currency": self.currency,
            "seq": self._seq,
            "carriers": [c.to_dict() for c in self.carriers.values()],
            "payables": [p.to_dict() for p in self.payables.values()],
            "disputes": [d.to_dict() for d in self.disputes.values()],
            "batches": [b.to_dict() for b in self.batches.values()],
            "settlement_requests": self._settlement_requests,
            "payments": self.payments.snapshot(),
        }

    def restore(self, data: dict[str, Any]) -> None:
        self.currency = data.get("currency", self.currency)
        self._seq = data.get("seq", 0)
        self.carriers = {c["id"]: Carrier.from_dict(c)
                         for c in data.get("carriers", [])}
        self.payables = {p["piece_id"]: Payable.from_dict(p)
                         for p in data.get("payables", [])}
        self.disputes = {d["dispute_no"]: Dispute.from_dict(d)
                         for d in data.get("disputes", [])}
        self.batches = {b["id"]: SettlementBatch.from_dict(b)
                        for b in data.get("batches", [])}
        self._settlement_requests = dict(data.get("settlement_requests", {}))
        self.payments.restore(data.get("payments", {}))
