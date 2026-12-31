"""測試 Track A 收費表確定性檢核與 verdict 強制升級邏輯。"""

import json
import subprocess
import sys
from pathlib import Path

from hospital_care_guide.pipelines.fee_verifier import (
    persist_hospital_failure_bundle,
    reconcile_bundle_file,
    reconcile_fee_verification,
    run_deterministic_fee_checks,
)
from hospital_care_guide.schemas.hospital_fees import (
    FeeVerificationReport,
    HospitalFeeExtraction,
)

FIXTURE = Path(__file__).resolve().parents[1] / "data/fixtures/sample_fee_extractions.json"


def test_fee_verifier_fixture_cases() -> None:
    cases = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert len(cases) == 4

    for case in cases:
        extraction = HospitalFeeExtraction.model_validate(case["extraction"])
        report = FeeVerificationReport.model_validate(case["verifier_report"])

        det_warnings = run_deterministic_fee_checks(extraction)
        reconciled = reconcile_fee_verification(extraction, report)

        assert reconciled.verdict == case["expected_verdict"], f"case={case['case']}"
        for prefix in case["expected_warning_prefixes"]:
            assert any(w.startswith(prefix) for w in det_warnings), (
                f"case={case['case']} 缺少預期警告 {prefix}，實際={det_warnings}"
            )


def _make_failure_bundle(hospital_id: str, note: str) -> dict:
    return {
        "extraction": {
            "hospital_id": hospital_id,
            "hospital_name": "測試醫院",
            "fee_12h_ntd": None,
            "fee_24h_ntd": None,
            "evidence": [],
            "notes": note,
        },
        "verification": {
            "hospital_id": hospital_id,
            "verdict": "unverifiable",
            "verifier_model": "none",
            "issues": [],
            "deterministic_warnings": [],
            "corrected_fields": {},
            "summary": note,
        },
    }


def test_persist_failure_writes_unverifiable_on_first_run_even_if_reconcile_raises(
    tmp_path: Path,
) -> None:
    def _boom(_hid: str, _bundle: dict) -> dict:
        raise RuntimeError("subprocess exited 1")

    failure = _make_failure_bundle("demo", "首次探索失敗")
    result = persist_hospital_failure_bundle(
        tmp_path,
        "demo",
        failure,
        reason="首次探索失敗",
        failed_at="2026-12-31T00:00:00+00:00",
        reconcile_fn=_boom,
    )
    saved = json.loads((tmp_path / "demo.json").read_text(encoding="utf-8"))
    assert result["verification"]["verdict"] == "unverifiable"
    assert saved["verification"]["verdict"] == "unverifiable"
    assert any("reconcile_failed" in w for w in saved["verification"]["deterministic_warnings"])


def test_persist_failure_preserves_existing_verified_bundle_on_refresh_or_not_found(
    tmp_path: Path,
) -> None:
    verified_bundle = {
        "extraction": {
            "hospital_id": "demo",
            "hospital_name": "測試醫院",
            "fee_12h_ntd": 1800,
            "fee_24h_ntd": 3000,
        },
        "verification": {
            "hospital_id": "demo",
            "verdict": "verified",
            "issues": [],
            "deterministic_warnings": [],
        },
    }
    target = tmp_path / "demo.json"
    target.write_text(json.dumps(verified_bundle, ensure_ascii=False), encoding="utf-8")

    # 模擬 discovery 回傳 found=false 或執行例外，皆須保留既有 verified。
    preserved = persist_hospital_failure_bundle(
        tmp_path,
        "demo",
        _make_failure_bundle("demo", "WAF 阻擋"),
        reason="WAF 阻擋",
        failed_at="2026-12-31T00:00:00+00:00",
        reconcile_fn=lambda _h, _b: (_ for _ in ()).throw(AssertionError("不應呼叫 reconcile")),
    )
    assert preserved == verified_bundle
    assert json.loads(target.read_text(encoding="utf-8")) == verified_bundle
    err_meta = json.loads((tmp_path / "_refresh_errors" / "demo.json").read_text(encoding="utf-8"))
    assert err_meta["preserved_verified_bundle"] is True
    assert err_meta["error"] == "WAF 阻擋"


def test_reconcile_bundle_file_and_module_cli(tmp_path: Path) -> None:
    bundle = {
        "extraction": {
            "hospital_id": "demo",
            "hospital_name": "測試醫院",
            "extracted_at": "2026-12-30T00:00:00Z",
            "extractor_model": "test",
            "fee_12h_ntd": 2800,
            "fee_24h_ntd": 1500,
            "evidence": [],
        },
        "verification": {
            "hospital_id": "demo",
            "verdict": "verified",
            "verifier_model": "test",
            "verified_at": "2026-12-30T00:00:00Z",
            "issues": [],
            "deterministic_warnings": [],
            "corrected_fields": {},
            "summary": "模擬誤判為 verified",
        },
        "tokens": {"total_tokens": 123},
    }

    direct_path = tmp_path / "direct.json"
    direct_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    verdict = reconcile_bundle_file(direct_path)
    updated = json.loads(direct_path.read_text(encoding="utf-8"))
    assert verdict == "needs_correction"
    assert updated["verification"]["verdict"] == "needs_correction"
    assert updated["tokens"] == {"total_tokens": 123}
    assert any(
        w.startswith("swapped_or_invalid_12h_24h")
        for w in updated["verification"]["deterministic_warnings"]
    )

    cli_path = tmp_path / "cli.json"
    cli_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "hospital_care_guide.pipelines.fee_verifier", str(cli_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "needs_correction"
    cli_updated = json.loads(cli_path.read_text(encoding="utf-8"))
    assert cli_updated["verification"]["verdict"] == "needs_correction"
    assert cli_updated["tokens"] == {"total_tokens": 123}

    bad_proc = subprocess.run(
        [sys.executable, "-m", "hospital_care_guide.pipelines.fee_verifier"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode != 0
