"""将本地交叉编码器重排模型导出为 ONNX 并执行 INT8 动态量化。

输入：`$HF_HOME/<模型短名>`（默认 `.cache/models/bge-reranker-base`）
输出：`$HF_HOME/<模型短名>-onnx-int8/model.int8.onnx` + 分词器文件 + `onnx-meta.json`

用法（项目根目录下）：
    set HF_HOME=.cache/models
    .venv\\Scripts\\python.exe scripts/export_onnx.py
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import pathlib
import sys
import time

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def export_and_quantize(source_dir: pathlib.Path, out_dir: pathlib.Path, opset: int = 17) -> dict:
    import torch
    from onnxruntime.quantization import QuantType, quantize_dynamic
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    if not source_dir.is_dir():
        raise FileNotFoundError("找不到本地重排权重目录：%s" % source_dir)

    out_dir.mkdir(parents=True, exist_ok=True)
    fp32_path = out_dir / "model.fp32.onnx"
    int8_path = out_dir / "model.int8.onnx"

    t0 = time.perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(str(source_dir), local_files_only=True)
    model = AutoModelForSequenceClassification.from_pretrained(str(source_dir), local_files_only=True)
    model.eval()

    dummy = tokenizer(
        ["专利法第二十二条", "发明专利权的期限是几年"],
        ["授予专利权的发明和实用新型，应当具备新颖性、创造性和实用性。", "发明专利权的期限为二十年。"],
        padding=True,
        truncation=True,
        max_length=64,
        return_tensors="pt",
    )

    class _LogitWrapper(torch.nn.Module):
        def __init__(self, inner: torch.nn.Module) -> None:
            super().__init__()
            self.inner = inner

        def forward(self, input_ids: torch.Tensor, attention_mask: torch.Tensor) -> torch.Tensor:
            return self.inner(input_ids=input_ids, attention_mask=attention_mask).logits

    wrapper = _LogitWrapper(model)
    wrapper.eval()

    export_kwargs = {
        "input_names": ["input_ids", "attention_mask"],
        "output_names": ["logits"],
        "dynamic_axes": {
            "input_ids": {0: "batch", 1: "seq"},
            "attention_mask": {0: "batch", 1: "seq"},
            "logits": {0: "batch"},
        },
        "opset_version": opset,
        "do_constant_folding": True,
    }
    if "dynamo" in inspect.signature(torch.onnx.export).parameters:
        export_kwargs["dynamo"] = False

    with torch.inference_mode():
        torch.onnx.export(
            wrapper,
            (dummy["input_ids"], dummy["attention_mask"]),
            str(fp32_path),
            **export_kwargs,
        )

    quantize_dynamic(
        model_input=str(fp32_path),
        model_output=str(int8_path),
        weight_type=QuantType.QInt8,
    )
    if fp32_path.is_file():
        fp32_path.unlink()
    data_sidecar = out_dir / "model.fp32.onnx.data"
    if data_sidecar.is_file():
        data_sidecar.unlink()

    tokenizer.save_pretrained(str(out_dir))

    weights_file = next(
        (source_dir / name for name in ("model.safetensors", "pytorch_model.bin") if (source_dir / name).is_file()),
        None,
    )
    source_bytes = weights_file.stat().st_size if weights_file else 0
    source_sha = _sha256(weights_file) if weights_file else ""
    int8_bytes = int8_path.stat().st_size

    # 自检：核对 3 条样本在 PyTorch FP32 与 ONNX INT8 下的排序一致性与单次耗时
    from src.retrieve.rerank import _OnnxCrossEncoder

    sample_pairs = [
        ("发明专利权的期限是几年", "《中华人民共和国专利法》\n第四十二条　发明专利权的期限为二十年，实用新型专利权的期限为十年。"),
        ("发明专利权的期限是几年", "《中华人民共和国专利法》\n第四十三条　专利权人应当自被授予专利权的当年开始缴纳年费。"),
        ("发明专利权的期限是几年", "《中华人民共和国商标法》\n第三十九条　注册商标的有效期为十年，自核准注册之日起计算。"),
    ]
    enc = tokenizer(
        [q for q, _ in sample_pairs],
        [t for _, t in sample_pairs],
        padding=True,
        truncation=True,
        max_length=512,
        return_tensors="pt",
    )
    t_pt0 = time.perf_counter()
    with torch.inference_mode():
        pt_scores = wrapper(enc["input_ids"], enc["attention_mask"]).reshape(-1).tolist()
    pt_ms = round((time.perf_counter() - t_pt0) * 1000, 2)

    onnx_runner = _OnnxCrossEncoder(out_dir)
    onnx_runner.predict(sample_pairs[:1])  # 预热一次 ORT 内存分配器
    t_ort0 = time.perf_counter()
    ort_scores = onnx_runner.predict(sample_pairs)
    ort_ms = round((time.perf_counter() - t_ort0) * 1000, 2)

    pt_order = sorted(range(len(sample_pairs)), key=lambda i: pt_scores[i], reverse=True)
    ort_order = sorted(range(len(sample_pairs)), key=lambda i: ort_scores[i], reverse=True)
    if pt_order[0] != ort_order[0]:
        raise RuntimeError("量化自检失败：PyTorch top-1 (%s) 与 ONNX INT8 top-1 (%s) 不一致" % (pt_order, ort_order))

    meta = {
        "source_dir": source_dir.name,
        "source_weights_file": weights_file.name if weights_file else None,
        "source_weights_bytes": source_bytes,
        "source_weights_sha256": source_sha,
        "onnx_file": int8_path.name,
        "onnx_int8_bytes": int8_bytes,
        "compression_ratio": round(source_bytes / int8_bytes, 2) if int8_bytes else None,
        "opset": opset,
        "quant_type": "QInt8",
        "export_seconds": round(time.perf_counter() - t0, 2),
        "self_check": {
            "pytorch_order": pt_order,
            "onnx_int8_order": ort_order,
            "sample3_pytorch_ms": pt_ms,
            "sample3_onnx_int8_ms": ort_ms,
        },
    }
    (out_dir / "onnx-meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return meta


def main() -> int:
    from src.config import load

    conf = load()
    cache_root = pathlib.Path(conf.model_cache_dir() or pathlib.Path(".cache/models"))
    short_name = conf.model.rerank_name.split("/")[-1]

    parser = argparse.ArgumentParser(description="导出并量化本地重排模型为 ONNX INT8")
    parser.add_argument("--source", default=str(cache_root / short_name), help="本地 PyTorch 权重目录")
    parser.add_argument("--out", default=str(cache_root / ("%s-onnx-int8" % short_name)), help="量化 ONNX 输出目录")
    parser.add_argument("--opset", type=int, default=17)
    args = parser.parse_args()

    meta = export_and_quantize(pathlib.Path(args.source), pathlib.Path(args.out), opset=args.opset)
    print(
        "导出完成: %s (%.1f MB -> %.1f MB, 压缩比 %sx, 耗时 %.1fs)"
        % (
            args.out,
            meta["source_weights_bytes"] / (1024 * 1024),
            meta["onnx_int8_bytes"] / (1024 * 1024),
            meta["compression_ratio"],
            meta["export_seconds"],
        )
    )
    print("自检 3 候选排序一致 %s | PyTorch %.1f ms vs ONNX INT8 %.1f ms" % (
        meta["self_check"]["onnx_int8_order"],
        meta["self_check"]["sample3_pytorch_ms"],
        meta["self_check"]["sample3_onnx_int8_ms"],
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
