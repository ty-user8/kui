"""生成模型名与服务端地址配置解析工具（L1）。"""

from __future__ import annotations

import os


def resolve_model(conf) -> str:
    """模型名：环境变量优先（便于临时换模型），否则用 `config.yaml` 的字面值。"""
    return os.environ.get(conf.llm.model_env, "").strip() or (getattr(conf.llm, "model_name", "") or "").strip()


def resolve_base_url(conf) -> str:
    """接口地址：环境变量优先，否则用 `config.yaml` 的字面值；都没有返回空串。"""
    return os.environ.get(conf.llm.base_url_env, "").strip() or (getattr(conf.llm, "base_url", "") or "").strip()
