"""測試裁判書 Stage 1 預篩召回率、逐字引句驗證器與 F1 評測工具。"""

import json
import subprocess
import sys
from pathlib import Path

from hospital_care_guide.connectors.judicial import iter_judgments
from hospital_care_guide.pipelines.entity_resolution import resolve_entities
from hospital_care_guide.pipelines.judgment_triage import (
    evaluate_triage_predictions,
    prefilter_judgment,
    verify_judgment_triage_result,
    verify_triage_file,
    verify_triage_pairs,
)
from hospital_care_guide.schemas.entities import CompanyRecord, TenderAward
from hospital_care_guide.schemas.judgments import (
    JudgmentDocument,
    JudgmentTriageResult,
    VerbatimQuote,
)

ENTITIES_FIXTURE = Path(__file__).resolve().parents[1] / "data/fixtures/sample_entities.json"
JUDGMENTS_FIXTURE = Path(__file__).resolve().parents[1] / "data/fixtures/sample_judgments.jsonl"


def _load_fixture():
    raw_ent = json.loads(ENTITIES_FIXTURE.read_text(encoding="utf-8"))
    clusters = resolve_entities(
        [TenderAward.model_validate(a) for a in raw_ent["awards"]],
        {k: CompanyRecord.model_validate(v) for k, v in raw_ent["companies"].items()},
    )
    docs = list(iter_judgments(JUDGMENTS_FIXTURE))
    gold = {}
    for line in JUDGMENTS_FIXTURE.read_text(encoding="utf-8").splitlines():
        if line.strip():
            obj = json.loads(line)
            gold[obj["JID"]] = obj["gold"]
    return clusters, docs, gold


def test_prefilter_recall_and_noise_reduction() -> None:
    clusters, docs, gold = _load_fixture()
    results = {doc.jid: prefilter_judgment(doc, clusters) for doc in docs}

    # 所有真正的照護疏失／違約案必須 100% 進入 LLM，不得漏抓。
    positive_jids = [jid for jid, g in gold.items() if g["is_care_negligence_or_breach"]]
    assert len(positive_jids) == 5
    for jid in positive_jids:
        assert results[jid].routing == "send_to_llm", f"漏抓陽性案件 {jid}"

    # 純車禍求償案必須全部被擋在 Stage 1，節省 Token。
    traffic_jids = [jid for jid, g in gold.items() if g["dispute_category"] == "traffic_accident_fee_claim"]
    assert len(traffic_jids) == 5
    dropped_traffic = sum(1 for jid in traffic_jids if results[jid].routing == "drop_noise")
    assert dropped_traffic == 5


def test_verbatim_quote_grounding_catches_hallucination_and_contradiction() -> None:
    _, docs, _ = _load_fixture()
    fall_doc = next(d for d in docs if d.jid.endswith("606,20250312,1"))

    good = JudgmentTriageResult(
        jid=fall_doc.jid,
        vendor_cluster_id="ent_12345678",
        vendor_name_matched="安康照顧服務有限公司",
        is_company_defendant=True,
        company_role="defendant",
        is_care_negligence_or_breach=True,
        dispute_category="care_negligence_injury",
        summary="照服員未拉床欄導致跌倒。",
        evidence_quotes=[
            VerbatimQuote(quote="被告 安康照顧服務有限公司", purpose="party_role"),
            VerbatimQuote(quote="未依醫囑拉起床欄即離開病房，致病患自行下床跌倒", purpose="negligence_fact"),
        ],
        confidence=0.95,
    )
    verified_good = verify_judgment_triage_result(fall_doc, good)
    assert verified_good.quote_grounding_verified is True
    assert verified_good.grounding_errors == []

    bad = good.model_copy(
        update={
            "company_role": "plaintiff",  # 邏輯矛盾
            "dispute_category": "traffic_accident_fee_claim",  # 邏輯矛盾
            "evidence_quotes": [
                VerbatimQuote(quote="本院判賠一千萬元且原告全勝", purpose="outcome")  # 捏造引句
            ],
        }
    )
    verified_bad = verify_judgment_triage_result(fall_doc, bad)
    assert verified_bad.quote_grounding_verified is False
    assert len(verified_bad.grounding_errors) >= 3


def test_evaluate_triage_predictions_f1() -> None:
    _, docs, gold = _load_fixture()
    preds = []
    for doc in docs:
        g = gold[doc.jid]
        preds.append(
            JudgmentTriageResult(
                jid=doc.jid,
                is_company_defendant=g["is_company_defendant"],
                company_role=g["company_role"],
                is_care_negligence_or_breach=g["is_care_negligence_or_breach"],
                dispute_category=g["dispute_category"],
                summary="gold check",
                evidence_quotes=[VerbatimQuote(quote=doc.full_text[:10], purpose="party_role")],
                confidence=1.0,
                quote_grounding_verified=True,
            )
        )
    metrics = evaluate_triage_predictions(gold, preds)
    assert metrics["is_company_defendant"]["f1"] == 1.0
    assert metrics["is_care_negligence_or_breach"]["f1"] == 1.0
    assert metrics["quote_grounding_pass_rate"] == 1.0


def test_verify_triage_pairs_normalizes_mismatched_jid_and_flags_manual_review() -> None:
    doc = JudgmentDocument(
        jid="DOC-A",
        full_text="原告 甲 被告 安康照顧服務有限公司 主文 被告應給付。",
    )
    pair = {
        "doc": doc.model_dump(),
        "result": JudgmentTriageResult(
            jid="WRONG-B",
            is_company_defendant=True,
            company_role="defendant",
            is_care_negligence_or_breach=True,
            dispute_category="care_contract_breach",
            summary="測試",
            evidence_quotes=[VerbatimQuote(quote="被告 安康照顧服務有限公司", purpose="party_role")],
            confidence=0.9,
        ).model_dump(),
    }

    verified = verify_triage_pairs([pair], max_chars_analyzed=12000)
    assert len(verified) == 1
    assert verified[0].jid == "DOC-A"
    assert verified[0].quote_grounding_verified is False
    assert verified[0].needs_manual_review is True
    assert any("案件 ID 不符" in e for e in verified[0].grounding_errors)


def test_verify_triage_pairs_flags_truncated_long_judgment() -> None:
    padding = "一般敘述文字。" * 2000
    tail_fact = "照服員於深夜未拉床欄導致病患重傷。"
    doc = JudgmentDocument(
        jid="LONG-1",
        full_text=f"原告 甲 被告 某公司\n主文\n{padding}\n{tail_fact}",
    )
    assert len(doc.full_text) > 12000

    pair = {
        "doc": doc.model_dump(),
        "input_truncated": True,
        "result": JudgmentTriageResult(
            jid="LONG-1",
            is_company_defendant=False,
            company_role="mentioned_only",
            is_care_negligence_or_breach=False,
            dispute_category="other_unrelated",
            summary="前段摘要",
            evidence_quotes=[VerbatimQuote(quote="原告 甲 被告 某公司", purpose="party_role")],
            confidence=0.8,
        ).model_dump(),
    }

    verified = verify_triage_pairs([pair], max_chars_analyzed=12000)
    assert verified[0].input_truncated is True
    assert verified[0].needs_manual_review is True
    assert verified[0].quote_grounding_verified is False
    assert any("截斷" in e for e in verified[0].grounding_errors)


def test_verify_triage_file_and_module_cli(tmp_path: Path) -> None:
    good_doc = JudgmentDocument(
        jid="DOC-OK",
        full_text="原告 甲 被告 安康照顧服務有限公司 主文 被告應給付。",
    )
    bad_doc = JudgmentDocument(
        jid="DOC-BAD",
        full_text="原告 乙 被告 康樂股份有限公司 主文 原告之訴駁回。",
    )
    pairs = [
        {
            "doc": good_doc.model_dump(),
            "result": JudgmentTriageResult(
                jid="DOC-OK",
                is_company_defendant=True,
                company_role="defendant",
                is_care_negligence_or_breach=True,
                dispute_category="care_contract_breach",
                summary="有效引句",
                evidence_quotes=[VerbatimQuote(quote="被告 安康照顧服務有限公司", purpose="party_role")],
                confidence=0.9,
            ).model_dump(),
        },
        {
            "doc": bad_doc.model_dump(),
            "result": JudgmentTriageResult(
                jid="WRONG-ID",
                is_company_defendant=True,
                company_role="defendant",
                is_care_negligence_or_breach=True,
                dispute_category="care_contract_breach",
                summary="錯置案件 ID",
                evidence_quotes=[VerbatimQuote(quote="不存在的捏造引句", purpose="outcome")],
                confidence=0.5,
            ).model_dump(),
        },
    ]

    src_path = tmp_path / "raw_pairs.json"
    src_path.write_text(json.dumps(pairs, ensure_ascii=False), encoding="utf-8")

    direct_dst = tmp_path / "nested" / "direct_out.json"
    verified_count, total_count = verify_triage_file(src_path, direct_dst, 12000)
    assert (verified_count, total_count) == (1, 2)
    direct_out = json.loads(direct_dst.read_text(encoding="utf-8"))
    assert direct_out[0]["quote_grounding_verified"] is True
    assert direct_out[1]["jid"] == "DOC-BAD"
    assert direct_out[1]["quote_grounding_verified"] is False
    assert direct_out[1]["needs_manual_review"] is True

    cli_dst = tmp_path / "cli_out.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hospital_care_guide.pipelines.judgment_triage",
            str(src_path),
            str(cli_dst),
            "12000",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "verified=1/2"
    cli_out = json.loads(cli_dst.read_text(encoding="utf-8"))
    assert cli_out == direct_out

    bad_proc = subprocess.run(
        [sys.executable, "-m", "hospital_care_guide.pipelines.judgment_triage", str(src_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode != 0
