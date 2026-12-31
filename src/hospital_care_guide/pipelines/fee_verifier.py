"""Track A：醫院看護收費表確定性合理性檢核與驗證結果整併。"""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from hospital_care_guide.schemas.hospital_fees import (
    FeeVerificationReport,
    HospitalFeeExtraction,
)

EFFECTIVE_DATE_RE = re.compile(
    r"^(?:1\d{2}[./\-年]\d{1,2}(?:[./\-月]\d{1,2}日?)?|20\d{2}[./\-]\d{1,2}(?:[./\-]\d{1,2})?)$"
)


def run_deterministic_fee_checks(extraction: HospitalFeeExtraction) -> list[str]:
    """用確定性區間與跨欄位規則攔截抄反、單位誤讀與缺證據問題。"""
    warnings: list[str] = []
    f12 = extraction.fee_12h_ntd
    f24 = extraction.fee_24h_ntd
    meal = extraction.meal_fee_ntd

    if f12 is not None and not (1000 <= f12 <= 3500):
        warnings.append(f"fee_12h_out_of_range: {f12}（預期 1,000–3,500 元）")
    if f24 is not None and not (1800 <= f24 <= 5500):
        warnings.append(f"fee_24h_out_of_range: {f24}（預期 1,800–5,500 元）")
    if meal is not None and not (0 <= meal <= 600):
        warnings.append(f"meal_fee_out_of_range: {meal}（預期 0–600 元）")

    if f12 is not None and f24 is not None:
        if f24 <= f12:
            warnings.append(
                f"swapped_or_invalid_12h_24h: fee_24h_ntd ({f24}) 必須大於 fee_12h_ntd ({f12})"
            )
        elif f12 > 0:
            ratio = f24 / f12
            if not (1.2 <= ratio <= 2.3):
                warnings.append(
                    f"ratio_12h_24h_unusual: 24h/12h 比值 {ratio:.2f}（預期 1.20–2.30）"
                )

    cny = extraction.cny_surcharge
    if cny.rule_type == "multiplier":
        if cny.multiplier is None or not (1.2 <= cny.multiplier <= 3.0):
            warnings.append(
                f"cny_multiplier_out_of_range: {cny.multiplier}（預期 1.2–3.0）"
            )
        if not (cny.raw_text and cny.raw_text.strip()):
            warnings.append("cny_rule_missing_raw_text: 春節倍率規則缺少原文引用")

    if extraction.effective_date:
        date_str = extraction.effective_date.strip()
        if not EFFECTIVE_DATE_RE.match(date_str):
            warnings.append(
                f"effective_date_unusual_format: {date_str}（預期民國如 113/01/01 或 ISO 2024-01-01）"
            )

    has_any_fee = any(v is not None for v in (f12, f24, meal))
    if not extraction.evidence:
        warnings.append("missing_provenance: 缺少 evidence 來源錨點")
    else:
        valid_anchor = any(
            bool(a.source_url.strip()) and bool(a.verbatim_quote.strip() or a.artifact_sha256)
            for a in extraction.evidence
        )
        if not valid_anchor:
            warnings.append("missing_provenance: evidence 缺少 source_url 或引句／雜湊")
    if has_any_fee and not extraction.evidence:
        warnings.append("ungrounded_fee_values: 有抽取價格但完全沒有證據錨點")

    return warnings


def reconcile_fee_verification(
    extraction: HospitalFeeExtraction,
    verifier_report: FeeVerificationReport,
) -> FeeVerificationReport:
    """整併獨立驗證 Agent 的意見與確定性檢查，只要出現嚴重異常就強制升級狀態。"""
    det_warnings = run_deterministic_fee_checks(extraction)
    merged_warnings = list(dict.fromkeys([*verifier_report.deterministic_warnings, *det_warnings]))

    has_critical_issue = any(issue.severity == "critical" for issue in verifier_report.issues)
    has_blocking_det = any(
        w.startswith(("swapped_or_invalid_12h_24h", "missing_provenance", "ungrounded_fee_values"))
        for w in det_warnings
    )
    has_any_fee = any(
        v is not None for v in (extraction.fee_12h_ntd, extraction.fee_24h_ntd, extraction.meal_fee_ntd)
    )

    # 無論是否有數值欄位，缺證據錨點皆不得維持 verified；但保留既有 unverifiable 供探索失敗紀錄。
    verdict = verifier_report.verdict
    if has_critical_issue or (has_blocking_det and (has_any_fee or verdict == "verified")):
        verdict = "needs_correction"

    return verifier_report.model_copy(
        update={
            "verdict": verdict,
            "deterministic_warnings": merged_warnings,
        }
    )


def _atomic_write_json(target_path: Path, payload: dict[str, Any]) -> None:
    """以同目錄暫存檔搭配 os.replace 原子寫入 JSON，避免中斷留下半截檔案。"""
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


def persist_hospital_failure_bundle(
    out_dir: Path,
    hospital_id: str,
    bundle: dict[str, Any],
    *,
    reason: str,
    failed_at: str,
    reconcile_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """統一處理探索失敗與執行例外：既有 verified 結果保留不動，首次失敗則落盤 unverifiable。"""
    existing_path = out_dir / f"{hospital_id}.json"
    if existing_path.is_file():
        try:
            existing_bundle = json.loads(existing_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            existing_bundle = None
        if (
            isinstance(existing_bundle, dict)
            and (existing_bundle.get("verification") or {}).get("verdict") == "verified"
        ):
            err_path = out_dir / "_refresh_errors" / f"{hospital_id}.json"
            _atomic_write_json(
                err_path,
                {
                    "hospital_id": hospital_id,
                    "failed_at": failed_at,
                    "error": reason,
                    "preserved_verified_bundle": True,
                },
            )
            return existing_bundle

    if reconcile_fn is not None:
        try:
            return reconcile_fn(hospital_id, bundle)
        except Exception as rec_exc:
            # 首次執行連確定性整併子程序也失敗時，不可再拋錯讓失敗狀態遺失，直接原子落盤 unverifiable。
            fallback = json.loads(json.dumps(bundle))
            verification = fallback.setdefault("verification", {})
            verification["verdict"] = "unverifiable"
            warnings = list(verification.get("deterministic_warnings") or [])
            warnings.append(f"reconcile_failed: {rec_exc}")
            verification["deterministic_warnings"] = list(dict.fromkeys(warnings))
            _atomic_write_json(existing_path, fallback)
            return fallback

    _atomic_write_json(existing_path, bundle)
    return bundle


def reconcile_bundle_file(path: Path) -> str:
    """讀取暫存 bundle 並就地原子整併確定性檢核結果，回傳最終 verdict。"""
    bundle = json.loads(path.read_text(encoding="utf-8"))
    extraction = HospitalFeeExtraction.model_validate(bundle["extraction"])
    report = FeeVerificationReport.model_validate(bundle["verification"])
    reconciled = reconcile_fee_verification(extraction, report)
    # 保留 tokens 等額外欄位，僅更新 verification 區塊後以原子置換寫回。
    bundle["verification"] = reconciled.model_dump()
    _atomic_write_json(path, bundle)
    return reconciled.verdict


def _main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="整併 Track A 醫院看護收費 bundle 的確定性合理性檢核與驗證報告。"
    )
    parser.add_argument("bundle_path", type=Path, help="待整併的 JSON bundle 檔案路徑")
    args = parser.parse_args(argv)
    print(reconcile_bundle_file(args.bundle_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
