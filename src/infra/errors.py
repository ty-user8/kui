"""协议无关的结构化领域与应用错误基类（L0）。

核心领域层（L1）与应用服务层（L2）只抛 `ServiceError`，不感知 HTTP 状态码或 JSON-RPC 错误码；
由 L3 协议适配层（`src/api/errors.py`、`src/mcp/server.py`、`src/cli/*`）各自映射为对应协议响应。
"""

from __future__ import annotations

REASON_NO_MATCH = "NO_MATCH"
REASON_FALLBACK_BM25 = "FALLBACK_BM25"
REASON_FILTER_RELAXED = "FILTER_RELAXED"


class ServiceError(Exception):
    """携带统一错误码与字段级上下文的协议无关异常。"""

    def __init__(self, code: str, message: str, detail: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}

    def body(self) -> dict:
        payload = {"code": self.code, "message": self.message}
        if self.detail:
            payload["detail"] = self.detail
        return payload
