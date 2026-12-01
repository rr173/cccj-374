"""业务错误与稳定错误码。

所有规则冲突都抛出 :class:`HandoverError`，HTTP 层据此映射为合适的状态码；
错误码字符串是对外契约的一部分，测试直接断言这些码。
"""

from __future__ import annotations


class HandoverError(Exception):
    """业务规则冲突基类。"""

    status = 422
    code = "RULE_VIOLATION"

    def __init__(self, message: str, *, code: str | None = None,
                 status: int | None = None, details: dict | None = None):
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status
        self.details = details or {}

    def to_dict(self) -> dict:
        body = {"error": {"code": self.code, "message": self.message}}
        if self.details:
            body["error"]["details"] = self.details
        return body


class NotFoundError(HandoverError):
    status = 404
    code = "NOT_FOUND"


class ConflictError(HandoverError):
    """责任链冲突：当前保管责任与报告事实不一致。"""

    status = 409
    code = "CHAIN_OF_CUSTODY_CONFLICT"


class ValidationError(HandoverError):
    status = 400
    code = "VALIDATION_ERROR"


class StateError(HandoverError):
    """实体当前状态不允许该操作（非责任链类的状态机冲突）。"""

    status = 422
    code = "INVALID_STATE"
