"""模拟打款端。

财务结算的打款动作不发起真实外部调用，统一经过本网关：

* 可按批次编号**先确定**成功或失败（``set_outcome``），再由服务侧
  通过回调送达或主动查询取得该结果——覆盖“延迟、丢失、重复送达”场景；
* 打款请求按批次编号幂等：同一批次编号不会重复打款，
  同编号不同金额视为冲突；
* 结果一经确定不可被矛盾结果覆盖（同编号不同结果 → 409）；
* 网关状态随服务快照持久化，进程恢复后仍能取得原结果收尾。
"""

from __future__ import annotations

from typing import Any, Optional

from .errors import ConflictError, ValidationError

SUCCESS = "success"
FAILURE = "failure"
OUTCOMES = (SUCCESS, FAILURE)


class MockPaymentGateway:
    """按批次编号记录打款请求与确定结果的模拟端（纯内存 + 快照）。"""

    def __init__(self) -> None:
        # batch_no -> {"batch_no", "amount", "requested_at", "request_count", "outcome"}
        self._records: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _check_batch_no(batch_no: str) -> None:
        if not batch_no or not isinstance(batch_no, str) or not batch_no.strip():
            raise ValidationError("batch_no 必填", code="MISSING_FIELD",
                                  details={"field": "batch_no"})

    def _get_or_create(self, batch_no: str) -> dict[str, Any]:
        rec = self._records.get(batch_no)
        if rec is None:
            rec = {"batch_no": batch_no, "amount": None,
                   "requested_at": None, "request_count": 0, "outcome": None}
            self._records[batch_no] = rec
        return rec

    def set_outcome(self, batch_no: str, outcome: str) -> dict[str, Any]:
        """按批次编号确定打款结果（可先于打款请求登记）。

        重复登记相同结果幂等；登记不同结果 → 409，原结果不被覆盖。
        """
        self._check_batch_no(batch_no)
        if outcome not in OUTCOMES:
            raise ValidationError(
                f"outcome 必须为 {'/'.join(OUTCOMES)}", code="INVALID_OUTCOME",
                details={"outcome": outcome})
        rec = self._get_or_create(batch_no)
        if rec["outcome"] is not None and rec["outcome"] != outcome:
            raise ConflictError(
                f"批次 {batch_no} 在打款端已确定为 {rec['outcome']}，"
                f"不能被矛盾结果 {outcome} 覆盖",
                code="PAYMENT_OUTCOME_CONFLICT",
                details={"batch_no": batch_no, "recorded": rec["outcome"],
                         "delivered": outcome})
        rec["outcome"] = outcome
        return dict(rec)

    def request_payment(self, batch_no: str, amount: int,
                        at: Optional[float] = None) -> dict[str, Any]:
        """记录一笔打款请求。同批次编号重复请求幂等（不重复打款）。"""
        self._check_batch_no(batch_no)
        rec = self._get_or_create(batch_no)
        if rec["amount"] is not None:
            if rec["amount"] != amount:
                raise ConflictError(
                    f"批次 {batch_no} 已按金额 {rec['amount']} 发起打款，"
                    f"不能以金额 {amount} 重复打款",
                    code="PAYMENT_REQUEST_CONFLICT",
                    details={"batch_no": batch_no, "recorded": rec["amount"],
                             "requested": amount})
            rec["request_count"] += 1  # 重复请求：幂等，不产生第二笔打款
            return dict(rec)
        rec["amount"] = amount
        rec["requested_at"] = at
        rec["request_count"] = 1
        return dict(rec)

    def get_record(self, batch_no: str) -> Optional[dict[str, Any]]:
        rec = self._records.get(batch_no)
        return dict(rec) if rec is not None else None

    def list_records(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._records.values()]

    # --- 持久化快照 -----------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        return {"records": [dict(r) for r in self._records.values()]}

    def restore(self, data: dict[str, Any]) -> None:
        self._records = {r["batch_no"]: dict(r)
                         for r in data.get("records", [])}
