"""模拟回执网关。

需求明确“只接模拟回执”：真实设备/封签回执系统不在本服务边界内。
所有外部确认（卸车、装车、交付的设备回执）都由本网关生成确定性的模拟回执，
不发起任何网络调用，测试中可注入固定时钟/序列以便断言。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any


@dataclass
class MockReceipt:
    receipt_no: str
    kind: str
    accepted: bool
    reference: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_no": self.receipt_no,
            "kind": self.kind,
            "accepted": self.accepted,
            "reference": self.reference,
            "payload": self.payload,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MockReceipt":
        return cls(
            receipt_no=data["receipt_no"], kind=data["kind"],
            accepted=data["accepted"], reference=data["reference"],
            payload=dict(data.get("payload", {})),
        )


class MockReceiptGateway:
    """生成模拟回执；线程安全，仅做本地编号与留档。"""

    def __init__(self) -> None:
        self._seq = 0
        self._lock = threading.Lock()
        self._archive: list[MockReceipt] = []

    def issue(self, kind: str, reference: str, payload: dict[str, Any] | None = None) -> MockReceipt:
        with self._lock:
            self._seq += 1
            seq = self._seq
        receipt = MockReceipt(
            receipt_no=f"RCP-{kind.upper()}-{seq:08d}",
            kind=kind,
            accepted=True,  # 模拟通道一律受理，业务冲突由领域层判定
            reference=reference,
            payload=payload or {},
        )
        with self._lock:
            self._archive.append(receipt)
        return receipt

    def list_receipts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [r.to_dict() for r in self._archive]

    # --- 持久化快照 -----------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"seq": self._seq,
                    "archive": [r.to_dict() for r in self._archive]}

    def restore(self, data: dict[str, Any]) -> None:
        with self._lock:
            self._seq = data.get("seq", 0)
            self._archive = [MockReceipt.from_dict(r)
                             for r in data.get("archive", [])]
