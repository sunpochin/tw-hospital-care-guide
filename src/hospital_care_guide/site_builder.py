"""將已處理且去識別化的資料輸出為靜態網站，並強制執行隱私洩漏檢查。"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from hospital_care_guide.pipelines.fee_verifier import reconcile_fee_verification
from hospital_care_guide.schemas.entities import TrackBPublicSummary
from hospital_care_guide.schemas.hospital_fees import (
    FeeVerificationReport,
    HospitalFeeExtraction,
)

ASSETS_DIR = Path(__file__).resolve().parent / "site_assets"
SITE_MARKER_FILE = ".hcg-site-marker"
SITE_MARKER_CONTENT = "tw-hospital-care-guide-static-site\n"
FEEDBACK_ISSUE_BASE_URL = "https://github.com/sunpochin/tw-hospital-care-guide/issues/new"
FEEDBACK_ISSUE_TEMPLATE = "hospital-fee.yml"
# 僅放行靜態卡片使用的公開回報 Issue 模板固定前綴，確保其餘 github.com 與個人帳號仍會被阻斷。
_ALLOWED_FEEDBACK_ENDPOINT_RE = re.compile(
    r"https://github\.com/sunpochin/tw-hospital-care-guide/issues/new\?template=hospital-fee\.yml(?=&|[\"'`\s]|$)"
)

# 採 fail-closed 規則阻斷個人帳號、本機路徑、程式碼倉庫與身分證字號誤入公開頁面。
FORBIDDEN_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("username_sunpochin", re.compile(r"sunpochin", re.IGNORECASE)),
    # 涵蓋 /Users/ 與 Windows 單／雙反斜線（JSON 跳脫後）使用者目錄路徑。
    ("local_home_path", re.compile(r"(?:/Users/|[A-Za-z]:\\{1,2}Users\\{1,2})")),
    ("github_url", re.compile(r"github\.com/", re.IGNORECASE)),
    ("gmail_address", re.compile(r"[A-Za-z0-9._%+-]+@gmail\.com", re.IGNORECASE)),
    # 改用 ASCII 英數邊界，確保緊鄰中文字（例如「證號A123456789止」）仍會被攔截。
    ("roc_national_id", re.compile(r"(?<![A-Za-z0-9])[A-Z][12]\d{8}(?![A-Za-z0-9])")),
)

TEXT_SUFFIXES = {".html", ".css", ".js", ".json", ".txt"}

VERDICT_SORT_ORDER = {
    "verified": 0,
    "needs_correction": 1,
    "unverifiable": 2,
    "pending": 3,
}


def _load_track_b_public_summary(summary_path: Path) -> TrackBPublicSummary:
    """以嚴格 Pydantic 契約載入去個資公開摘要，取代脆弱的 Markdown 正則反解析。"""
    return TrackBPublicSummary.model_validate_json(
        summary_path.read_text(encoding="utf-8")
    )


def _sanitize_evidence(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """移除本機 artifact_path，避免絕對路徑或使用者目錄外洩。"""
    sanitized: list[dict[str, Any]] = []
    for item in evidence:
        sanitized.append(
            {
                "source_url": item.get("source_url") or "",
                "artifact_type": item.get("artifact_type") or "html",
                "artifact_sha256": item.get("artifact_sha256"),
                "page_number": item.get("page_number"),
                "verbatim_quote": item.get("verbatim_quote") or "",
            }
        )
    return sanitized


def _extract_public_source_url(evidence: list[dict[str, Any]]) -> str | None:
    """從已去識別化證據中取出第一個合法公開 HTTP(S) 網址，排除本機或腳本協定。"""
    for item in evidence:
        raw_url = item.get("source_url")
        if not isinstance(raw_url, str):
            continue
        candidate = raw_url.strip()
        if not candidate or any(ch.isspace() for ch in candidate):
            continue
        parsed = urlsplit(candidate)
        if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
            return candidate
    return None


def _build_hospital_feedback_url(
    *,
    name: str,
    hospital_id: str,
    evidence: list[dict[str, Any]],
) -> str:
    """組裝僅含公開醫院資訊的零個資 GitHub Issue 預填連結。"""
    hospital_label = f"{name} ({hospital_id})"
    params: dict[str, str] = {
        "template": FEEDBACK_ISSUE_TEMPLATE,
        "title": f"[Fee] {hospital_label}",
        "hospital": hospital_label,
    }
    public_source_url = _extract_public_source_url(evidence)
    if public_source_url is not None:
        params["source_url"] = public_source_url
    return f"{FEEDBACK_ISSUE_BASE_URL}?{urlencode(params)}"


def build_site_payload(
    targets_path: Path = Path("src/hospital_care_guide/workflows/hospital_targets.json"),
    fees_dir: Path = Path("data/processed/hospital_fees"),
    track_b_summary_path: Path = Path("data/processed/track_b_public_summary.json"),
) -> dict[str, Any]:
    """組裝靜態網站所需的去識別化 JSON 資料。"""
    targets = json.loads(targets_path.read_text(encoding="utf-8"))
    fee_bundles: dict[str, dict[str, Any]] = {}

    if fees_dir.exists():
        for path in sorted(fees_dir.glob("*.json")):
            bundle = json.loads(path.read_text(encoding="utf-8"))
            hid = str(bundle.get("extraction", {}).get("hospital_id") or path.stem)
            fee_bundles[hid] = bundle

    hospitals: list[dict[str, Any]] = []
    for target in targets:
        hid = target["hospital_id"]
        bundle = fee_bundles.get(hid)
        if bundle:
            extraction = HospitalFeeExtraction.model_validate(bundle["extraction"])
            raw_verif = bundle.get("verification")
            if raw_verif:
                verif = reconcile_fee_verification(
                    extraction, FeeVerificationReport.model_validate(raw_verif)
                )
                verdict = verif.verdict
                verif_summary = verif.summary
                verif_issues = [i.model_dump() for i in verif.issues]
                det_warnings = verif.deterministic_warnings
                verified_at = verif.verified_at
            else:
                verdict = "unverifiable"
                verif_summary = "尚未完成獨立驗證。"
                verif_issues = []
                det_warnings = []
                verified_at = None

            ext_dict = extraction.model_dump()
            sanitized_evidence = _sanitize_evidence(ext_dict["evidence"])
            hospitals.append(
                {
                    "hospital_id": hid,
                    "name": target["name"],
                    "level": target["level"],
                    "county": target["county"],
                    "official_domain": target["official_domain"],
                    "status": "covered",
                    "verdict": verdict,
                    "service_model": ext_dict["service_model"],
                    "fee_12h_ntd": ext_dict["fee_12h_ntd"],
                    "fee_24h_ntd": ext_dict["fee_24h_ntd"],
                    "meal_fee_ntd": ext_dict["meal_fee_ntd"],
                    "meal_fee_policy": ext_dict["meal_fee_policy"],
                    "cny_surcharge": ext_dict["cny_surcharge"],
                    "isolation_or_special_surcharge": ext_dict["isolation_or_special_surcharge"],
                    "effective_date": ext_dict["effective_date"],
                    "notes": ext_dict["notes"],
                    "evidence": sanitized_evidence,
                    "feedback_url": _build_hospital_feedback_url(
                        name=target["name"],
                        hospital_id=hid,
                        evidence=sanitized_evidence,
                    ),
                    "verification": {
                        "summary": verif_summary,
                        "verified_at": verified_at,
                        "issues": verif_issues,
                        "deterministic_warnings": det_warnings,
                    },
                }
            )
        else:
            hospitals.append(
                {
                    "hospital_id": hid,
                    "name": target["name"],
                    "level": target["level"],
                    "county": target["county"],
                    "official_domain": target["official_domain"],
                    "status": "pending",
                    "verdict": "pending",
                    "service_model": "pending",
                    "fee_12h_ntd": None,
                    "fee_24h_ntd": None,
                    "meal_fee_ntd": None,
                    "meal_fee_policy": "unknown",
                    "cny_surcharge": {
                        "rule_type": "not_specified",
                        "multiplier": None,
                        "flat_add_ntd": None,
                        "days_description": None,
                        "raw_text": None,
                    },
                    "isolation_or_special_surcharge": None,
                    "effective_date": None,
                    "notes": "尚待後續批次蒐集與獨立驗證官方公告。",
                    "evidence": [],
                    "feedback_url": _build_hospital_feedback_url(
                        name=target["name"],
                        hospital_id=hid,
                        evidence=[],
                    ),
                    "verification": None,
                }
            )

    hospitals.sort(
        key=lambda h: (VERDICT_SORT_ORDER.get(h["verdict"], 9), h["county"], h["name"])
    )

    track_b_summary = _load_track_b_public_summary(track_b_summary_path)
    cross_by_hospital = {
        highlight.hospital_id: [v.model_dump() for v in highlight.vendors]
        for highlight in track_b_summary.cross_track_highlights
        if highlight.hospital_id
    }

    for hospital in hospitals:
        hospital["cross_track_vendors"] = cross_by_hospital.get(hospital["hospital_id"], [])

    covered = sum(1 for h in hospitals if h["status"] == "covered")
    verified = sum(1 for h in hospitals if h["verdict"] == "verified")
    track_b = track_b_summary.model_dump()

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "kpis": {
            "total_target_hospitals": len(hospitals),
            "covered_hospitals": covered,
            "verified_hospitals": verified,
            "track_b_clusters": track_b_summary.cluster_count,
            "track_b_total_award_ntd": track_b_summary.total_award_amount_ntd,
        },
        "hospitals": hospitals,
        "track_b": track_b,
    }


def assert_no_privacy_leaks(output_dir: Path) -> None:
    """掃描輸出目錄所有文字檔，只要命中禁詞或個資格式立即中止。"""
    for path in sorted(output_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in TEXT_SUFFIXES and path.name != "_headers":
            continue
        content = path.read_text(encoding="utf-8", errors="replace")
        # 僅遮罩固定模板前綴以維持前後文邊界，查詢參數仍須完整受隱私規則檢查。
        scannable = _ALLOWED_FEEDBACK_ENDPOINT_RE.sub(
            "https://feedback.invalid/issues/new?template=hospital-fee.yml",
            content,
        )
        for rule_name, pattern in FORBIDDEN_LEAK_PATTERNS:
            match = pattern.search(scannable)
            if match:
                rel = path.relative_to(output_dir)
                raise ValueError(
                    f"隱私檢查未通過：{rel} 命中規則 {rule_name}（片段：{match.group(0)}）"
                )


def _validate_output_dir(output_dir: Path, protected_paths: list[Path]) -> Path:
    """在清理或替換輸出目錄前嚴格把關，避免誤刪工作目錄、上層目錄或輸入資料。"""
    if output_dir.is_symlink():
        raise ValueError(f"拒絕使用符號連結作為靜態網站輸出目錄：{output_dir}")
    target = output_dir.resolve()
    cwd = Path.cwd().resolve()
    repo_root = Path(__file__).resolve().parents[2]

    if target == target.parent:
        raise ValueError(f"拒絕使用檔案系統根目錄作為輸出目錄：{target}")
    if target == cwd or cwd.is_relative_to(target):
        raise ValueError(f"拒絕使用工作目錄或其上層目錄作為輸出目錄：{target}")
    if target == repo_root or repo_root.is_relative_to(target):
        raise ValueError(f"拒絕使用專案根目錄或其上層目錄作為輸出目錄：{target}")

    for raw_inp in protected_paths:
        inp = raw_inp.resolve()
        if target == inp or target.is_relative_to(inp) or inp.is_relative_to(target):
            raise ValueError(f"輸出目錄不可與輸入路徑重疊：{target} vs {inp}")

    if target.exists():
        if not target.is_dir():
            raise ValueError(f"輸出路徑已存在且非目錄：{target}")
        if any(target.iterdir()):
            marker = target / SITE_MARKER_FILE
            expected = SITE_MARKER_CONTENT.encode("utf-8")
            is_generated = False
            try:
                # 僅接受內容完全吻合的普通檔案，避免誤刪含同名網站檔案的目錄。
                if not marker.is_symlink() and marker.is_file():
                    with marker.open("rb") as stream:
                        is_generated = stream.read(len(expected) + 1) == expected
            except OSError:
                pass
            if not is_generated:
                raise ValueError(
                    f"拒絕覆寫非空且未識別為靜態網站產物的目錄：{target}"
                )
    return target


def build_static_site(
    output_dir: Path = Path("site/dist"),
    targets_path: Path = Path("src/hospital_care_guide/workflows/hospital_targets.json"),
    fees_dir: Path = Path("data/processed/hospital_fees"),
    track_b_summary_path: Path = Path("data/processed/track_b_public_summary.json"),
) -> dict[str, Any]:
    """於暫存目錄建置並完成 fail-closed 隱私掃描，通過後才原子切換至目標目錄。"""
    target = _validate_output_dir(
        output_dir,
        protected_paths=[targets_path, fees_dir, track_b_summary_path, ASSETS_DIR],
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=".site_stage_", dir=target.parent))
    backup_dir: Path | None = None

    try:
        for asset_name in ("index.html", "styles.css", "app.js", "_headers", "robots.txt"):
            shutil.copy2(ASSETS_DIR / asset_name, stage_dir / asset_name)

        payload = build_site_payload(
            targets_path=targets_path,
            fees_dir=fees_dir,
            track_b_summary_path=track_b_summary_path,
        )
        data_dir = stage_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "site_data.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        # 寫入固定的標記內容，避免不同平台的換行轉換影響下次安全建置。
        (stage_dir / SITE_MARKER_FILE).write_bytes(SITE_MARKER_CONTENT.encode("utf-8"))

        # 必須先通過隱私檢查才發布至目標目錄，確保未通過掃描的產物絕不會落地暴露。
        assert_no_privacy_leaks(stage_dir)

        if target.exists():
            backup_dir = target.parent / f".site_backup_{stage_dir.name.removeprefix('.site_stage_')}"
            target.rename(backup_dir)
        try:
            stage_dir.rename(target)
        except Exception:
            if backup_dir and backup_dir.exists() and not target.exists():
                backup_dir.rename(target)
            raise
        if backup_dir and backup_dir.exists():
            shutil.rmtree(backup_dir)
        return payload
    except Exception:
        if stage_dir.exists():
            shutil.rmtree(stage_dir)
        raise
