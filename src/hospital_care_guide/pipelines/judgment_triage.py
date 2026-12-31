"""司法院裁判書兩階段撈針：Stage 1 確定性預篩、Stage 3 逐字引句驗證與 F1 評測。"""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from collections.abc import Sequence
from pathlib import Path

from hospital_care_guide.pipelines.entity_resolution import normalize_tw_name
from hospital_care_guide.schemas.entities import CanonicalEntityCluster
from hospital_care_guide.schemas.judgments import (
    JudgmentDocument,
    JudgmentTriageResult,
    PreFilterResult,
)

CAR_ACCIDENT_TERMS: tuple[str, ...] = (
    "車禍",
    "交通事故",
    "肇事",
    "過失傷害",
    "強制汽車責任保險",
    "行車事故",
    "機車",
    "自小客車",
    "看護費用",
)

CARE_DISPUTE_TERMS: tuple[str, ...] = (
    "照顧服務員",
    "照服員",
    "看護中心",
    "看護公司",
    "看護工",
    "勞動合作社",
    "跌倒",
    "壓傷",
    "褥瘡",
    "燙傷",
    "嗆咳",
    "委任契約",
    "承攬",
    "僱用人責任",
    "民法第188條",
    "照護疏失",
)


def extract_party_header(full_text: str) -> str:
    """只切「主文」之前（或前 1,500 字）以鎖定原告、被告等訴訟當事人欄位。"""
    # 台灣裁判書常見「主　文」或含空白排版，用正規式比對並以原始索引切片。
    match = re.search(r"主[\s\u3000]*文", full_text)
    if match:
        return full_text[: min(match.start(), 1500)]
    return full_text[:1500]


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def prefilter_judgment(
    doc: JudgmentDocument,
    clusters: list[CanonicalEntityCluster],
) -> PreFilterResult:
    """Stage 1 確定性雜訊過濾：在進 LLM 前先刷掉絕大多數車禍求償看護費判決。"""
    full_norm = normalize_tw_name(doc.full_text)
    header_norm = normalize_tw_name(extract_party_header(doc.full_text))

    matched_cluster_ids: list[str] = []
    matched_names: list[str] = []
    matched_in_party_header = False

    for cluster in clusters:
        # 過短詞幹（< 3 字）極易誤撞日常詞彙，因此僅比對長度 >= 3 的別名與詞幹。
        terms = {
            normalize_tw_name(t)
            for t in [*cluster.aliases, cluster.brand_stem]
            if len(normalize_tw_name(t)) >= 3
        }
        hit_term: str | None = None
        for term in sorted(terms, key=len, reverse=True):
            if term in header_norm:
                matched_in_party_header = True
                hit_term = term
                break
            if term in full_norm and hit_term is None:
                hit_term = term
        if hit_term:
            matched_cluster_ids.append(cluster.cluster_id)
            matched_names.append(cluster.canonical_name)

    car_hits = [term for term in CAR_ACCIDENT_TERMS if term in doc.full_text]
    care_hits = [term for term in CARE_DISPUTE_TERMS if term in doc.full_text]
    car_score = len(car_hits)
    care_score = len(care_hits)

    reasons: list[str] = []
    if matched_in_party_header:
        reasons.append(f"當事人表頭命中追蹤廠商：{', '.join(matched_names)}")
        routing = "send_to_llm"
    elif matched_cluster_ids and care_score >= 1:
        reasons.append(
            f"全文命中廠商且含照護爭議詞（{', '.join(care_hits[:4])}）"
        )
        routing = "send_to_llm"
    elif care_score >= 3 and car_score < 3:
        reasons.append(
            f"高照護疏失訊號（{care_score}）且低車禍雜訊（{car_score}）"
        )
        routing = "send_to_llm"
    else:
        if car_score >= 1:
            reasons.append(f"疑似車禍求償雜訊（命中：{', '.join(car_hits[:4])}）")
        if not matched_cluster_ids:
            reasons.append("未命中追蹤廠商")
        routing = "drop_noise"

    return PreFilterResult(
        jid=doc.jid,
        matched_cluster_ids=matched_cluster_ids,
        matched_names=matched_names,
        matched_in_party_header=matched_in_party_header,
        car_accident_noise_score=car_score,
        care_dispute_signal_score=care_score,
        routing=routing,
        reasons=reasons,
    )


def verify_judgment_triage_result(
    doc: JudgmentDocument,
    result: JudgmentTriageResult,
    *,
    max_chars_analyzed: int | None = None,
) -> JudgmentTriageResult:
    """確定性反幻覺驗證：逐字比對引句是否真在判決書原文中，並檢查邏輯矛盾與截斷狀態。"""
    compact_doc = _compact(doc.full_text)
    errors: list[str] = []
    needs_manual_review = result.needs_manual_review
    normalized_jid = result.jid

    if result.jid != doc.jid:
        errors.append(f"案件 ID 不符：result.jid={result.jid!r} != doc.jid={doc.jid!r}")
        # 輸出統一正規化回真實來源 doc.jid，防止分析結果掛錯案件編號。
        normalized_jid = doc.jid
        needs_manual_review = True

    input_truncated = result.input_truncated or (
        max_chars_analyzed is not None and len(doc.full_text) > max_chars_analyzed
    )
    if input_truncated:
        errors.append("原文超過單次模型視窗上限（已截斷），須人工覆核完整判決書")
        needs_manual_review = True

    if not result.evidence_quotes:
        errors.append("缺少原文逐字引句（evidence_quotes 為空）")

    for idx, ev in enumerate(result.evidence_quotes):
        compact_quote = _compact(ev.quote)
        if not compact_quote:
            errors.append(f"第 {idx + 1} 條引句為空白")
        elif compact_quote not in compact_doc:
            errors.append(f"第 {idx + 1} 條引句未出現於原文：{ev.quote[:40]}")

    if result.is_company_defendant and result.company_role != "defendant":
        errors.append(
            f"邏輯矛盾：is_company_defendant=True 但 company_role={result.company_role}"
        )

    if not result.is_company_defendant and result.company_role == "defendant":
        errors.append(
            "邏輯矛盾：company_role=defendant 但 is_company_defendant=False"
        )

    if result.is_care_negligence_or_breach and result.dispute_category in {
        "traffic_accident_fee_claim",
        "labor_dispute",
        "other_unrelated",
    }:
        errors.append(
            f"邏輯矛盾：is_care_negligence_or_breach=True 但 dispute_category={result.dispute_category}"
        )

    grounded = len(errors) == 0 and len(result.evidence_quotes) > 0
    return result.model_copy(
        update={
            "jid": normalized_jid,
            "input_truncated": input_truncated,
            "needs_manual_review": needs_manual_review,
            "quote_grounding_verified": grounded,
            "grounding_errors": errors,
        }
    )


def verify_triage_pairs(
    pairs: list[dict],
    *,
    max_chars_analyzed: int | None = None,
) -> list[JudgmentTriageResult]:
    """批次執行 workflow 產出之 (doc, result) 確定性驗證，並傳遞截斷旗標。"""
    verified: list[JudgmentTriageResult] = []
    for pair in pairs:
        doc = JudgmentDocument.model_validate(pair["doc"])
        raw_res = dict(pair["result"])
        if pair.get("input_truncated"):
            raw_res["input_truncated"] = True
        res = JudgmentTriageResult.model_validate(raw_res)
        verified.append(
            verify_judgment_triage_result(
                doc,
                res,
                max_chars_analyzed=max_chars_analyzed,
            )
        )
    return verified


def _prf(tp: int, fp: int, fn: int) -> dict[str, float]:
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return {
        "tp": float(tp),
        "fp": float(fp),
        "fn": float(fn),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
    }


def evaluate_triage_predictions(
    gold: dict[str, dict],
    preds: list[JudgmentTriageResult],
) -> dict[str, object]:
    """對照黃金標籤計算兩項核心布林欄位的 P/R/F1 與引句落地通過率。"""
    pred_map = {p.jid: p for p in preds}
    def_tp = def_fp = def_fn = 0
    care_tp = care_fp = care_fn = 0

    for jid, label in gold.items():
        pred = pred_map.get(jid)
        gold_def = bool(label.get("is_company_defendant"))
        gold_care = bool(label.get("is_care_negligence_or_breach"))
        pred_def = pred.is_company_defendant if pred else False
        pred_care = pred.is_care_negligence_or_breach if pred else False

        if gold_def and pred_def:
            def_tp += 1
        elif not gold_def and pred_def:
            def_fp += 1
        elif gold_def and not pred_def:
            def_fn += 1

        if gold_care and pred_care:
            care_tp += 1
        elif not gold_care and pred_care:
            care_fp += 1
        elif gold_care and not pred_care:
            care_fn += 1

    grounded_count = sum(1 for p in preds if p.quote_grounding_verified)
    pass_rate = (grounded_count / len(preds)) if preds else 0.0
    return {
        "total_gold": len(gold),
        "total_preds": len(preds),
        "is_company_defendant": _prf(def_tp, def_fp, def_fn),
        "is_care_negligence_or_breach": _prf(care_tp, care_fp, care_fn),
        "quote_grounding_pass_rate": round(pass_rate, 4),
    }


def _atomic_write_json_list(target_path: Path, payload: list[dict]) -> None:
    """以同目錄暫存檔搭配 os.replace 原子寫入 JSON 陣列，避免中斷覆寫壞既有結果。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=target_path.parent,
        prefix=f".{target_path.stem}.",
        suffix=".tmp.json",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
        os.replace(tmp_path, target_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def verify_triage_file(src: Path, dst: Path, max_chars: int) -> tuple[int, int]:
    """讀取原始配對 JSON 並驗證寫出至 dst，回傳 (引句落地通過數, 總筆數)。"""
    pairs = json.loads(src.read_text(encoding="utf-8"))
    out = [
        r.model_dump()
        for r in verify_triage_pairs(pairs, max_chars_analyzed=max_chars)
    ]
    _atomic_write_json_list(dst, out)
    verified = sum(1 for r in out if r["quote_grounding_verified"])
    return verified, len(out)


def _main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="執行 Track B 裁判書分類結果之確定性引句落地與邏輯不變式驗證。"
    )
    parser.add_argument("src", type=Path, help="workflow 輸出的原始配對 JSON 路徑")
    parser.add_argument("dst", type=Path, help="驗證完成後的結果 JSON 輸出路徑")
    parser.add_argument("max_chars", type=int, help="單次送入模型的判決全文上限字數")
    args = parser.parse_args(argv)
    verified, total = verify_triage_file(args.src, args.dst, args.max_chars)
    print(f"verified={verified}/{total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
