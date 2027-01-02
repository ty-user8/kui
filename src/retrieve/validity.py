"""同名多版本法规时效状态机：判定现行有效、已公布尚未施行与已被新修订版替代。

不修改检索索引与 `/search` 排序（保证离线检索评测基线稳定），
在快照与取证层为每个文档计算相对于基准日 `as_of` 的精确效力状态与可读提示。
"""

from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass
from datetime import datetime

from src.retrieve.article_router import BOOK_MARKS_RE

STATUS_EFFECTIVE = "effective"
STATUS_AMENDED = "amended"
STATUS_NOT_YET_EFFECTIVE = "not_yet_effective"

FLAG_VERSION_AMENDED = "VERSION_AMENDED"
FLAG_VERSION_NOT_YET_EFFECTIVE = "VERSION_NOT_YET_EFFECTIVE"


@dataclass(frozen=True)
class ValidityInfo:
    doc_id: str
    status: str
    label: str
    publish_date: str = ""
    effective_date: str = ""
    newer_doc_id: str | None = None
    newer_publish_date: str | None = None
    pending_revision_date: str | None = None


def _norm_title(title: str) -> str:
    return BOOK_MARKS_RE.sub("", (title or "").strip())


@dataclass(frozen=True)
class ValidityCatalog:
    by_doc_id: dict[str, ValidityInfo]
    as_of: str

    @classmethod
    def from_documents(cls, documents: list[dict], as_of: str | None = None) -> "ValidityCatalog":
        ref_date = (as_of or datetime.now().strftime("%Y-%m-%d"))[:10]
        clusters: dict[str, list[dict]] = {}
        for doc in documents:
            did = doc.get("doc_id")
            if not did:
                continue
            key = _norm_title(doc.get("title") or "") or did
            clusters.setdefault(key, []).append(doc)

        by_doc: dict[str, ValidityInfo] = {}
        for _title_key, group in clusters.items():
            ordered = sorted(
                group,
                key=lambda d: (
                    (d.get("publish_date") or "")[:10],
                    (d.get("effective_date") or "")[:10],
                    d.get("doc_id") or "",
                ),
            )
            in_effect: list[dict] = []
            future_docs: list[dict] = []
            for doc in ordered:
                eff = (doc.get("effective_date") or "")[:10]
                if eff and eff > ref_date:
                    future_docs.append(doc)
                else:
                    in_effect.append(doc)

            for doc in future_docs:
                did = doc["doc_id"]
                pub = (doc.get("publish_date") or "")[:10]
                eff = (doc.get("effective_date") or "")[:10]
                by_doc[did] = ValidityInfo(
                    doc_id=did,
                    status=STATUS_NOT_YET_EFFECTIVE,
                    label="已公布尚未施行（%s起施行）" % eff,
                    publish_date=pub,
                    effective_date=eff,
                )

            if in_effect:
                latest_eff = in_effect[-1]
                latest_id = latest_eff["doc_id"]
                latest_pub = (latest_eff.get("publish_date") or "")[:10]
                latest_eff_date = (latest_eff.get("effective_date") or "")[:10]
                pending_eff = (
                    (future_docs[-1].get("effective_date") or "")[:10]
                    if future_docs and ((future_docs[-1].get("publish_date") or "")[:10] >= latest_pub)
                    else None
                )
                if pending_eff:
                    eff_label = "现行有效（有待施行修订版，%s起施行）" % pending_eff
                else:
                    eff_label = "现行有效"
                by_doc[latest_id] = ValidityInfo(
                    doc_id=latest_id,
                    status=STATUS_EFFECTIVE,
                    label=eff_label,
                    publish_date=latest_pub,
                    effective_date=latest_eff_date,
                    pending_revision_date=pending_eff,
                )
                for older in in_effect[:-1]:
                    oid = older["doc_id"]
                    opub = (older.get("publish_date") or "")[:10]
                    oeff = (older.get("effective_date") or "")[:10]
                    by_doc[oid] = ValidityInfo(
                        doc_id=oid,
                        status=STATUS_AMENDED,
                        label="已有新修订版（%s公布）" % latest_pub,
                        publish_date=opub,
                        effective_date=oeff,
                        newer_doc_id=latest_id,
                        newer_publish_date=latest_pub,
                    )

        return cls(by_doc_id=by_doc, as_of=ref_date)

    @classmethod
    def from_manifest_and_chunks(
        cls,
        manifest_path: pathlib.Path | None,
        chunk_index: dict[str, dict],
        as_of: str | None = None,
    ) -> "ValidityCatalog":
        docs_by_id: dict[str, dict] = {}
        if manifest_path is not None and pathlib.Path(manifest_path).is_file():
            raw = json.loads(pathlib.Path(manifest_path).read_text(encoding="utf-8"))
            items = raw.get("documents", []) if isinstance(raw, dict) else raw
            for item in items:
                if item.get("doc_id"):
                    docs_by_id[item["doc_id"]] = dict(item)
        for meta in chunk_index.values():
            did = meta.get("doc_id")
            if did and did not in docs_by_id:
                docs_by_id[did] = {
                    "doc_id": did,
                    "title": meta.get("title") or "",
                    "publish_date": meta.get("publish_date") or "",
                    "effective_date": meta.get("effective_date") or "",
                }
        return cls.from_documents(list(docs_by_id.values()), as_of=as_of)

    def get(self, doc_id: str | None) -> ValidityInfo:
        if doc_id and doc_id in self.by_doc_id:
            return self.by_doc_id[doc_id]
        return ValidityInfo(doc_id=doc_id or "", status=STATUS_EFFECTIVE, label="现行有效")

    def flags_for_docs(self, doc_ids: list[str | None]) -> list[str]:
        flags: list[str] = []
        for did in doc_ids:
            info = self.get(did)
            if info.status == STATUS_AMENDED and FLAG_VERSION_AMENDED not in flags:
                flags.append(FLAG_VERSION_AMENDED)
            elif info.status == STATUS_NOT_YET_EFFECTIVE and FLAG_VERSION_NOT_YET_EFFECTIVE not in flags:
                flags.append(FLAG_VERSION_NOT_YET_EFFECTIVE)
        return flags
