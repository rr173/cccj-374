"""JSON 文件持久化。

快照式持久化：每次成功的写操作后，把服务完整状态（货运责任链 + 财务结算 +
模拟回执/打款端）序列化为 JSON 原子写盘；进程重启后从快照恢复，
货运与结算状态均可继续查询和办理——包括“模拟打款端已确定结果、
结算批次尚未入账”的中间态。

写盘采用 临时文件 + os.replace，避免崩溃时留下半个文件。
"""

from __future__ import annotations

import json
import os
from typing import Any, Optional


class JsonFileStore:
    """单文件 JSON 快照存储。"""

    def __init__(self, path: str) -> None:
        self.path = path

    def load(self) -> Optional[dict[str, Any]]:
        """读取快照；文件不存在返回 None（全新启动）。"""
        if not os.path.exists(self.path):
            return None
        with open(self.path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def save(self, state: dict[str, Any]) -> None:
        """原子写入快照。"""
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
