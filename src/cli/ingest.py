"""入库命令行入口（L3）：解析命令行参数并调用 `src.ingest.pipeline.run_ingest`。

用法（项目根目录下）：
    set RAG_DB_PATH=data\\rag.db
    .venv\\Scripts\\python.exe -m src.cli.ingest --source v01_subset
"""

from __future__ import annotations

import argparse
import pathlib
import sys

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config import ConfigError, load  # noqa: E402
from src.ingest.pipeline import (  # noqa: E402
    INGEST_RUN_ID,
    SOURCE_FORMAT,
    SPLITTERS,
    IngestAborted,
    build_document,
    decide_action,
    load_manifest,
    pick_files,
    run_ingest,
    write_quality_report,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="按切分策略解析入库并写入 SQLite")
    parser.add_argument("--source", choices=("v01_subset", "full"), default="v01_subset")
    parser.add_argument("--parent-child", action="store_true", help="按父子结构入库：parent 聚合、child 建索引")
    parser.add_argument("--force", action="store_true", help="忽略内容哈希，全量重写（默认增量：内容未变则跳过）")
    parser.add_argument(
        "--strategy",
        choices=tuple(SPLITTERS),
        default=None,
        help="覆盖 config 的 split.strategy：fixed / recursive / sliding / article",
    )
    args = parser.parse_args()

    try:
        conf = load()
        conf.require_db_path()
    except ConfigError as exc:
        print("配置错误: %s" % exc)
        return 2

    if args.strategy is not None:
        import dataclasses

        conf = dataclasses.replace(conf, split=dataclasses.replace(conf.split, strategy=args.strategy))

    try:
        result = run_ingest(conf, source=args.source, parent_child=args.parent_child, force=args.force)
    except IngestAborted as exc:
        print(exc.message)
        for item in exc.failed:
            print("  失败 %s: %s" % (item["file_name"], item["reason"]))
        return 3 if exc.code == "PARSE_FAILURE_RATE_EXCEEDED" else 4

    print(
        "文件 %d 篇：待写入 %d、内容未变 %d、重复内容 %d、失败 %d（失败率 %.1f%%）"
        % (
            result["inserted"] + result["skipped"] + len(result["failed"]),
            result["inserted"],
            result["skipped_unchanged"],
            result["skipped_duplicate"],
            len(result["failed"]),
            result["failure_rate"] * 100,
        )
    )
    for item in result["failed"]:
        print("  失败 %s: %s" % (item["file_name"], item["reason"]))
    print(
        "入库完成：documents=%d、chunks=%d、parents=%d、source_format=%s"
        % (result["documents"], result["chunks"], result["parents"], SOURCE_FORMAT)
    )
    quality = result["quality"]
    print(
        "质量报告：字符 %d（表格排除 %d，占 %.2f%%）、含表格文档 %d 篇、条号覆盖 %.1f%% → %s"
        % (
            quality["chars_total"],
            quality["excluded_chars"],
            quality["excluded_ratio"] * 100,
            quality["tables_count"],
            quality["article_coverage"] * 100,
            result["report_path"],
        )
    )
    return 0


__all__ = [
    "INGEST_RUN_ID",
    "SOURCE_FORMAT",
    "SPLITTERS",
    "IngestAborted",
    "build_document",
    "decide_action",
    "load_manifest",
    "main",
    "pick_files",
    "run_ingest",
    "write_quality_report",
]


if __name__ == "__main__":
    raise SystemExit(main())
