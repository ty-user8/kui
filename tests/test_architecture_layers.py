"""AST 静态分层架构契约测试：强制守住四层单向依赖、L3 多协议适配器横向隔离与离线评测纯净性。"""

from __future__ import annotations

import ast
import pathlib
import unittest

SRC_ROOT = pathlib.Path(__file__).resolve().parents[1] / "src"

OFFLINE_L1_PACKAGES = {"parse", "split", "index", "retrieve", "ingest", "eval"}


def classify_module(mod: str) -> tuple[int, str]:
    """返回 `(层级序号 0..3, 子域或适配器标签)`；未知模块抛 AssertionError 防止新文件漏管。"""
    parts = mod.split(".")
    if parts[0] != "src":
        raise ValueError(f"非 src 模块：{mod}")
    if len(parts) == 1:
        return 0, "root"

    top = parts[1]
    if top in ("config", "trace", "infra", "store"):
        return 0, top
    if top in ("parse", "split", "index", "retrieve", "ingest", "eval", "generate"):
        return 1, top
    if top == "services":
        return 2, "services"
    if top == "agent":
        if len(parts) >= 3 and parts[2] == "ui":
            return 3, "ui"
        return 2, "agent"
    if top in ("api", "cli", "mcp", "ui"):
        return 3, top
    raise AssertionError(f"未登记架构分层的模块：{mod}（请在架构契约中明确其所属层级）")


def _iter_src_imports(py_file: pathlib.Path) -> list[tuple[int, str]]:
    """扫描文件内所有 AST Import / ImportFrom（含函数内延迟导入），返回 `[(行号, 目标模块名)]`。"""
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                candidate = f"{node.module}.{alias.name}"
                cand_file = SRC_ROOT.parent / pathlib.Path(*candidate.split("."))
                if cand_file.with_suffix(".py").is_file() or (cand_file / "__init__.py").is_file():
                    found.append((node.lineno, candidate))
                else:
                    found.append((node.lineno, node.module))
    return found


class TestArchitectureLayers(unittest.TestCase):
    def test_every_src_module_is_classified(self):
        files = sorted(SRC_ROOT.rglob("*.py"))
        self.assertGreater(len(files), 25)
        for path in files:
            rel = path.relative_to(SRC_ROOT.parent).with_suffix("")
            parts = [p for p in rel.parts if p != "__init__"] or ["src"]
            mod = ".".join(parts)
            layer, tag = classify_module(mod)
            self.assertIn(layer, (0, 1, 2, 3), f"{mod} -> {tag}")

    def test_unidirectional_layer_dependencies_and_adapter_isolation(self):
        violations: list[str] = []
        for path in sorted(SRC_ROOT.rglob("*.py")):
            rel = path.relative_to(SRC_ROOT.parent).with_suffix("")
            parts = [p for p in rel.parts if p != "__init__"] or ["src"]
            src_mod = ".".join(parts)
            src_layer, src_tag = classify_module(src_mod)

            for lineno, target in _iter_src_imports(path):
                # 规则 A：L1 离线检索/入库/评测子域严禁依赖 openai 或生成子域（保证离线与 CI 0 LLM 耦合）
                if src_layer == 1 and src_tag in OFFLINE_L1_PACKAGES:
                    if target == "openai" or target.startswith("openai.") or target.startswith("src.generate"):
                        violations.append(f"{src_mod}:{lineno} [L1:{src_tag}] 违规依赖生成/LLM 模块 {target}")
                        continue

                if not (target == "src" or target.startswith("src.")):
                    continue

                dst_layer, dst_tag = classify_module(target)
                # 规则 B：禁止下层反向导入上层
                if dst_layer > src_layer:
                    violations.append(
                        f"{src_mod}:{lineno} [L{src_layer}:{src_tag}] 反向依赖上层 {target} [L{dst_layer}:{dst_tag}]"
                    )
                # 规则 C：L3 四个协议/展示适配器（api / cli / mcp / ui）之间严禁横向互相导入
                elif src_layer == 3 and dst_layer == 3 and src_tag != dst_tag:
                    violations.append(
                        f"{src_mod}:{lineno} [L3:{src_tag}] 横向耦合另一接入适配器 {target} [L3:{dst_tag}]"
                    )

        self.assertEqual(violations, [], "检测到分层架构违规：\n  " + "\n  ".join(violations))

    def test_top_level_ui_entrypoints_do_not_couple_with_other_l3_adapters(self):
        repo_root = SRC_ROOT.parent
        violations: list[str] = []
        for name in ("app.py", "app_agent.py"):
            path = repo_root / name
            for lineno, target in _iter_src_imports(path):
                if not (target == "src" or target.startswith("src.")):
                    continue
                dst_layer, dst_tag = classify_module(target)
                if dst_layer == 3 and dst_tag != "ui":
                    violations.append(f"{name}:{lineno} [L3:ui] 横向耦合另一接入适配器 {target} [L3:{dst_tag}]")
        self.assertEqual(violations, [], "顶层 UI 入口存在横向适配器耦合：\n  " + "\n  ".join(violations))

    def test_rag_service_raises_protocol_agnostic_error_and_api_facade_maps_to_api_error(self):
        from src.api import service as api_service
        from src.api.errors import ApiError
        from src.infra.errors import ServiceError
        from src.services import rag_service

        with self.assertRaises(ServiceError) as svc_ctx:
            rag_service.validate_query("   ")
        self.assertNotIsInstance(svc_ctx.exception, ApiError)
        self.assertEqual(svc_ctx.exception.code, "INVALID_REQUEST")

        with self.assertRaises(ApiError) as api_ctx:
            api_service.validate_query("   ")
        self.assertIsInstance(api_ctx.exception, ServiceError)
        self.assertEqual(api_ctx.exception.status, 400)


if __name__ == "__main__":
    unittest.main()
