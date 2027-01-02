"""有界并发舱壁执行器（L0）：用固定线程池 + 非阻塞信号量杜绝超时请求导致的后台线程无限堆积。

当调用方因超时提前返回时，底层阻塞任务（如 CPU 推理或远程 I/O）仍在工作线程中运行；
本模块通过 `future.add_done_callback` 在底层任务**真正结束**时才归还信号量槽位，
槽位占满期间新任务立即收到 `BulkheadBusyError` 并由上层执行确定性降级。
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable


class BulkheadBusyError(RuntimeError):
    """并发槽位已满，拒绝排队以保护进程资源。"""


class BoundedExecutor:
    """带非阻塞槽位守卫的有界线程池。"""

    def __init__(self, max_workers: int = 2, thread_name_prefix: str = "rag-worker") -> None:
        if max_workers < 1:
            raise ValueError("max_workers 必须为正整数：%d" % max_workers)
        self.max_workers = int(max_workers)
        self._slots = threading.BoundedSemaphore(self.max_workers)
        self._pool = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix=thread_name_prefix)

    def run(self, fn: Callable[..., Any], *args: Any, timeout_s: float, **kwargs: Any) -> Any:
        """在时限 `timeout_s` 秒内执行 `fn`；槽位已满抛 `BulkheadBusyError`，超时抛 `TimeoutError`。"""
        if not self._slots.acquire(blocking=False):
            raise BulkheadBusyError("并发执行槽位已满（max_workers=%d）" % self.max_workers)
        try:
            future = self._pool.submit(fn, *args, **kwargs)
        except Exception:
            self._slots.release()
            raise
        future.add_done_callback(lambda _f: self._slots.release())
        return future.result(timeout=timeout_s)


RERANK_EXECUTOR = BoundedExecutor(max_workers=2, thread_name_prefix="rag-rerank")
LLM_EXECUTOR = BoundedExecutor(max_workers=8, thread_name_prefix="rag-llm")
