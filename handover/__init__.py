"""编组交接服务（train consist handover service）。

领域包不依赖 HTTP 框架，所有业务规则集中在 :mod:`handover.service`，
``httpapi`` 只是薄适配层，方便离线补传场景的自动化测试。
"""

__all__ = ["service", "models", "errors", "receipts", "httpapi"]
