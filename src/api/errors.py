"""错误码到 HTTP 状态码的统一映射（L3 HTTP 适配层）。

核心服务层抛出的协议无关 `ServiceError` 在 HTTP 边界统一转换为 `ApiError`，
错误码字符串与 OpenAPI 契约逐字一致。
"""

from __future__ import annotations

from src.infra.errors import (
    REASON_FALLBACK_BM25,
    REASON_FILTER_RELAXED,
    REASON_NO_MATCH,
    ServiceError,
)

CODE_TO_STATUS = {
    "INVALID_REQUEST": 400,
    "ENTRY_UNSAFE_PATH": 400,
    "ENTRY_TOO_LARGE": 413,
    "ENTRY_UNSUPPORTED_FORMAT": 415,
    "PARSE_FAILED": 422,
    "PARSE_FAILURE_RATE_EXCEEDED": 422,
    "INDEX_EMPTY": 409,
    "RUN_NOT_FOUND": 404,
    "CONFIG_MISSING_KEY": 500,
    "INTERNAL_ERROR": 500,
    # 降级类不是错误码，HTTP 仍为 200，只在 reason 里标
    "ASK_TIMEOUT": 200,
    "CITATION_INVALID": 200,
    "ABSTAIN_LOW_CONFIDENCE": 200,
    "ABSTAIN_OUT_OF_JURISDICTION": 200,
}


class ApiError(ServiceError):
    """HTTP 接口层异常：继承 `ServiceError`，附加 HTTP `status` 映射。"""

    @property
    def status(self) -> int:
        return CODE_TO_STATUS.get(self.code, 500)


def error_body(code: str, message: str, detail: dict | None = None) -> dict:
    return ApiError(code, message, detail).body()


__all__ = [
    "CODE_TO_STATUS",
    "REASON_FALLBACK_BM25",
    "REASON_FILTER_RELAXED",
    "REASON_NO_MATCH",
    "ApiError",
    "error_body",
]
