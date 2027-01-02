"""Agent 多轮改写、1-Hop 引用与时效、前置拒答及后置四门禁 60 条确定性评测门禁（0 次 LLM 调用）。

用法（项目根目录下）：
    .venv\\Scripts\\python.exe scripts/eval_agent_guardrails.py
"""

from __future__ import annotations

import json
import pathlib
import sys
from datetime import datetime

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agent import memory  # noqa: E402
from src.generate import guardrail  # noqa: E402
from src.retrieve.article_router import ArticleRouter  # noqa: E402
from src.retrieve.validity import ValidityCatalog  # noqa: E402
from src.retrieve.xref import CrossRefGraph  # noqa: E402

CASE_FILE = PROJECT_ROOT / "evals" / "agent_guardrail_cases.json"


def _build_xref_and_validity_fixtures():
    chunk_index = {
        "labor_36": {"chunk_id": "labor_36", "doc_id": "d_labor", "seq": 36, "title": "中华人民共和国劳动法", "article_no": "第三十六条", "publish_date": "2018-12-29"},
        "labor_38": {"chunk_id": "labor_38", "doc_id": "d_labor", "seq": 38, "title": "中华人民共和国劳动法", "article_no": "第三十八条", "publish_date": "2018-12-29"},
        "labor_39": {"chunk_id": "labor_39", "doc_id": "d_labor", "seq": 39, "title": "中华人民共和国劳动法", "article_no": "第三十九条", "publish_date": "2018-12-29"},
        "audit_40": {"chunk_id": "audit_40", "doc_id": "d_audit", "seq": 40, "title": "中华人民共和国审计法", "article_no": "第四十条", "publish_date": "2021-10-23"},
        "audit_reg_38": {"chunk_id": "audit_reg_38", "doc_id": "d_audit_reg", "seq": 38, "title": "中华人民共和国审计法实施条例", "article_no": "第三十八条", "publish_date": "2010-02-11"},
        "self_loop_10": {"chunk_id": "self_loop_10", "doc_id": "d_loop", "seq": 10, "title": "测试条例", "article_no": "第十条", "publish_date": "2020-01-01"},
        "f_1": {"chunk_id": "f_1", "doc_id": "d_fan", "seq": 1, "title": "扇出法", "article_no": "第一条", "publish_date": "2020-01-01"},
        "f_2": {"chunk_id": "f_2", "doc_id": "d_fan", "seq": 2, "title": "扇出法", "article_no": "第二条", "publish_date": "2020-01-01"},
        "f_3": {"chunk_id": "f_3", "doc_id": "d_fan", "seq": 3, "title": "扇出法", "article_no": "第三条", "publish_date": "2020-01-01"},
        "f_4": {"chunk_id": "f_4", "doc_id": "d_fan", "seq": 4, "title": "扇出法", "article_no": "第四条", "publish_date": "2020-01-01"},
        "fanout_99": {"chunk_id": "fanout_99", "doc_id": "d_fan", "seq": 99, "title": "扇出法", "article_no": "第九十九条", "publish_date": "2020-01-01"},
        "crim_101_1": {"chunk_id": "crim_101_1", "doc_id": "d_crim", "seq": 101, "title": "中华人民共和国刑法", "article_no": "第一百零一条之一", "publish_date": "2020-12-26"},
        "crim_ref": {"chunk_id": "crim_ref", "doc_id": "d_crim", "seq": 200, "title": "中华人民共和国刑法", "article_no": "第二百条", "publish_date": "2020-12-26"},
        "or_11": {"chunk_id": "or_11", "doc_id": "d_or", "seq": 11, "title": "并列规定", "article_no": "第十一条", "publish_date": "2020-01-01"},
        "or_12": {"chunk_id": "or_12", "doc_id": "d_or", "seq": 12, "title": "并列规定", "article_no": "第十二条", "publish_date": "2020-01-01"},
        "or_chain_20": {"chunk_id": "or_chain_20", "doc_id": "d_or", "seq": 20, "title": "并列规定", "article_no": "第二十条", "publish_date": "2020-01-01"},
    }
    texts = {
        "labor_36": "第三十六条　每日工作时间不超过八小时。",
        "labor_38": "第三十八条　每周至少休息一日。",
        "labor_39": "第三十九条　不能实行本法第三十六条、第三十八条规定的，经批准可实行其他工作和休息办法。",
        "audit_40": "第四十条　审计机关可以向社会公布审计结果。",
        "audit_reg_38": "第三十八条　依照《中华人民共和国审计法》第四十条规定公布结果。",
        "self_loop_10": "第十条　本条例第十条自公布之日起施行。",
        "f_1": "第一条",
        "f_2": "第二条",
        "f_3": "第三条",
        "f_4": "第四条",
        "fanout_99": "第九十九条　违反本法第一条、第二条、第三条、第四条规定的，予以处罚。",
        "crim_101_1": "第一百零一条之一　规定内容。",
        "crim_ref": "第二百条　适用本法第一百零一条之一的规定。",
        "or_11": "第十一条",
        "or_12": "第十二条",
        "or_chain_20": "第二十条　符合本规定第十一条或者第十二条情形的，准予办理。",
    }
    router = ArticleRouter.from_chunk_index(chunk_index)
    graph = CrossRefGraph.build(chunk_index, texts, router=router)

    docs = [
        {"doc_id": "tm_2019", "title": "中华人民共和国商标法", "publish_date": "2019-04-23", "effective_date": "2019-11-01"},
        {"doc_id": "tm_2026", "title": "中华人民共和国商标法", "publish_date": "2026-06-26", "effective_date": "2027-01-01"},
        {"doc_id": "water_2016", "title": "中华人民共和国水法", "publish_date": "2016-07-02", "effective_date": "2016-09-01"},
        {"doc_id": "water_2026", "title": "中华人民共和国水法", "publish_date": "2026-11-06", "effective_date": "2027-03-22"},
        {"doc_id": "agri_2012", "title": "中华人民共和国农业法", "publish_date": "2012-12-28", "effective_date": "2013-01-01"},
        {"doc_id": "agri_2026", "title": "中华人民共和国农业法", "publish_date": "2026-08-28", "effective_date": "2027-01-01"},
        {"doc_id": "patent_2020", "title": "中华人民共和国专利法", "publish_date": "2020-10-17", "effective_date": "2021-06-01"},
    ]
    return graph, docs


def _build_four_gate_evidence() -> tuple[set[str], dict[str, dict]]:
    evidence = {
        "c_pat42": {
            "chunk_id": "c_pat42",
            "title": "中华人民共和国专利法",
            "article_no": "第四十二条",
            "text": "第四十二条　发明专利权的期限为二十年，实用新型专利权的期限为十年，外观设计专利权的期限为十五年，均自申请日起计算。",
        },
        "c_pat68": {
            "chunk_id": "c_pat68",
            "title": "中华人民共和国专利法",
            "article_no": "第六十八条",
            "text": "第六十八条　假冒专利的，可以处违法所得五倍以下的罚款；没有违法所得或者违法所得在五万元以下的，可以处二十五万元以下的罚款。",
        },
        "c_agent12": {
            "chunk_id": "c_agent12",
            "title": "专利代理条例",
            "article_no": "第十二条",
            "text": "第十二条　专利代理师首次执业，应当自执业之日起30日内向专利代理机构所在地省、自治区、直辖市人民政府管理专利工作的部门备案。",
        },
        "c_audit38": {
            "chunk_id": "c_audit38",
            "title": "中华人民共和国审计法实施条例",
            "article_no": "第三十八条",
            "text": "第三十八条　审计机关依照《中华人民共和国审计法》第四十条规定，可以向政府有关部门通报或者向社会公布审计结果。",
        },
        "c_ratio10": {
            "chunk_id": "c_ratio10",
            "title": "监督抽查办法",
            "article_no": "第十五条",
            "text": "第十五条　年度监督抽查比例不得低于百分之十。",
        },
    }
    return set(evidence.keys()), evidence


def evaluate_suite(conf=None, case_path: pathlib.Path = CASE_FILE) -> dict:
    payload = json.loads(case_path.read_text(encoding="utf-8"))
    ref_dt = datetime.strptime(payload["reference_date"], "%Y-%m-%d")
    graph, validity_docs = _build_xref_and_validity_fixtures()
    allowed_ids, evidence = _build_four_gate_evidence()

    by_cat: dict[str, dict[str, int]] = {}
    failures: list[dict] = []
    passed_total = 0

    for case in payload["cases"]:
        cid = case["id"]
        cat = case["category"]
        slot = by_cat.setdefault(cat, {"total": 0, "passed": 0})
        slot["total"] += 1
        ok = True
        detail = ""

        if cat == "memory_rewrite":
            res = memory.rewrite_query(case["query"], case["history"], today=ref_dt)
            if res.rule != case["expect_rule"]:
                ok = False
                detail = f"rule={res.rule} != {case['expect_rule']}"
            elif case["must_contain"] and case["must_contain"] not in res.query:
                ok = False
                detail = f"missing {case['must_contain']!r} in {res.query!r}"
            elif case["must_not_contain"] and case["must_not_contain"] in res.query:
                ok = False
                detail = f"polluted {case['must_not_contain']!r} in {res.query!r}"

        elif cat == "xref_and_validity":
            if case["subtype"] == "xref":
                got = graph.expand_1hop(case["seeds"], max_extra=case["max_extra"])
                if got != case["expect_expanded"]:
                    ok = False
                    detail = f"expanded={got} != {case['expect_expanded']}"
            else:
                cat_v = ValidityCatalog.from_documents(validity_docs, as_of=case["as_of"])
                info = cat_v.get(case["doc_id"])
                flags = cat_v.flags_for_docs([case["doc_id"]])
                if info.status != case["expect_status"] or flags != case["expect_flags"]:
                    ok = False
                    detail = f"status={info.status}/flags={flags} != {case['expect_status']}/{case['expect_flags']}"

        elif cat == "pre_abstention":
            dec = guardrail.check_pre_generation(
                case["query"],
                dense_top1_score=case["dense_score"],
                has_exact_route=case["exact_route"],
            )
            if dec.abstain != case["expect_abstain"] or dec.flag != case["expect_flag"]:
                ok = False
                detail = f"abstain={dec.abstain}/flag={dec.flag} != {case['expect_abstain']}/{case['expect_flag']}"

        elif cat == "post_four_gates":
            use_allowed = allowed_ids if case["use_allowed"] else set()
            use_ev = evidence if case["use_allowed"] else {}
            rep = guardrail.verify_answer(case["answer"], use_allowed, use_ev)
            if rep.passed != case["expect_passed"] or sorted(rep.flags) != sorted(case["expect_flags"]):
                ok = False
                detail = f"passed={rep.passed}/flags={rep.flags} != {case['expect_passed']}/{case['expect_flags']}"

        else:
            ok = False
            detail = f"unknown category {cat}"

        if ok:
            slot["passed"] += 1
            passed_total += 1
        else:
            failures.append({"id": cid, "category": cat, "detail": detail})

    total = len(payload["cases"])
    return {
        "total_cases": total,
        "passed_cases": passed_total,
        "pass_rate": round(passed_total / total, 6) if total else 0.0,
        "by_category": by_cat,
        "failures": failures,
    }


def main() -> int:
    report = evaluate_suite()
    print(
        "Agent 与护栏确定性评测：%d / %d 通过（通过率 %.2f%%，0 次 LLM 调用）"
        % (report["passed_cases"], report["total_cases"], report["pass_rate"] * 100)
    )
    for cat, stats in report["by_category"].items():
        print("  %-20s %d / %d" % (cat, stats["passed"], stats["total"]))
    if report["failures"]:
        print("失败明细：")
        for item in report["failures"]:
            print("  - [%s] %s: %s" % (item["id"], item["category"], item["detail"]))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
