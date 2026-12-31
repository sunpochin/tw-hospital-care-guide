"""針對 PR #1 CodeRabbit 審查修正的回歸測試。"""

from __future__ import annotations

import ast
import io
import json
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from typer.testing import CliRunner

from hospital_care_guide.cli import app
from hospital_care_guide.connectors.judicial import iter_judgments
from hospital_care_guide.connectors.mohw import _extract_from_pdf, load_mohw_integrated_care
from hospital_care_guide.connectors.pcc import PccClient, extract_winning_awards_from_record
from hospital_care_guide.connectors.twcompany import parse_twcompany_payload
from hospital_care_guide.pipelines.entity_resolution import (
    normalize_tw_address,
    render_entity_report_markdown,
    resolve_entities,
    strip_legal_shell,
)
from hospital_care_guide.pipelines.fee_verifier import reconcile_fee_verification
from hospital_care_guide.pipelines.judgment_triage import (
    extract_party_header,
    verify_judgment_triage_result,
)
from hospital_care_guide.schemas.entities import (
    CanonicalEntityCluster,
    CompanyRecord,
    EntityMatchEdge,
    TenderAward,
)
from hospital_care_guide.schemas.hospital_fees import (
    FeeVerificationReport,
    HospitalFeeExtraction,
)
from hospital_care_guide.schemas.judgments import (
    JudgmentDocument,
    JudgmentTriageResult,
    VerbatimQuote,
)
from hospital_care_guide.site_builder import assert_no_privacy_leaks, build_static_site


def test_pcc_unpaired_tax_id_and_failed_detail_budget(tmp_path: Path) -> None:
    # 單一統編若未透過投標廠商索引配對得標者，不可臆測歸給得標商。
    record = {
        "date": 20261228,
        "job_number": "UNPAIRED1",
        "unit_id": "U1",
        "unit_name": "某醫院",
        "award_amount": 100000,
        "brief": {
            "type": "決標公告",
            "title": "看護標案",
            "companies": {
                "ids": ["99887766"],
                "names": ["得標廠商甲", "落選廠商乙"],
                "id_key": {"99887766": ["投標廠商:投標廠商2:廠商代碼"]},
                "name_key": {
                    "得標廠商甲": [
                        "投標廠商:投標廠商1:廠商名稱",
                        "決標品項:第1品項:得標廠商1:得標廠商",
                    ],
                    "落選廠商乙": ["投標廠商:投標廠商2:廠商名稱"],
                },
            },
        },
    }
    awards = extract_winning_awards_from_record(record)
    assert len(awards) == 1
    assert awards[0].vendor_name == "得標廠商甲"
    assert awards[0].vendor_tax_id is None

    # 失敗的明細請求亦須計入 max_detail_lookups 預算。
    client = PccClient(cache_dir=tmp_path / "cache", min_interval_sec=0.0)
    try:
        client.search_by_title = MagicMock(  # type: ignore[method-assign]
            return_value={"records": [record, {**record, "job_number": "UNPAIRED2"}], "total_pages": 1}
        )
        client.fetch_tender_detail = MagicMock(  # type: ignore[method-assign]
            side_effect=httpx.ConnectError("boom")
        )
        client.fetch_awards(["看護"], max_pages=1, max_detail_lookups=1)
        assert client.fetch_tender_detail.call_count == 1
    finally:
        client.close()


def test_twcompany_preserves_json_nulls() -> None:
    company = parse_twcompany_payload(
        "12345678",
        {
            "data": {
                "公司名稱": "測試照護有限公司",
                "登記現況": None,
                "代表人姓名": None,
                "公司所在地": None,
            }
        },
    )
    assert company.status is None
    assert company.representative is None
    assert company.address is None

    business = parse_twcompany_payload(
        "87654321",
        {
            "data": {
                "商業名稱": "測試企業社",
                "現況": None,
                "負責人姓名": None,
                "地址": None,
            }
        },
    )
    assert business.status is None
    assert business.representative is None
    assert business.address is None


def test_entity_resolution_conflicts_aliases_and_redaction() -> None:
    # 中文數字樓層與「企業有限公司」後綴順序
    _, b1 = normalize_tw_address("台北市信義區市府路1號三樓")
    _, b2 = normalize_tw_address("台北市信義區市府路1號五樓之二")
    assert b1 == b2 == "台北市信義區市府路1號"
    stem, hint = strip_legal_shell("安康企業有限公司")
    assert stem == "安康"
    assert hint == "company"

    # 衝突統編同名不可硬併，且無統編節點不可橋接兩個不同統編。
    awards = [
        TenderAward(
            job_number="J1", unit_id="U", unit_name="H", title="T", award_date=20260101,
            award_amount=100, vendor_name="忻安企業社", vendor_tax_id="00626079",
        ),
        TenderAward(
            job_number="J2", unit_id="U", unit_name="H", title="T", award_date=20260102,
            award_amount=200, vendor_name="忻安企業社", vendor_tax_id="85493271",
        ),
        TenderAward(
            job_number="J3", unit_id="U", unit_name="H", title="T", award_date=20260103,
            award_amount=50, vendor_name="忻安企業社", vendor_tax_id=None,
        ),
    ]
    clusters = resolve_entities(awards, {})
    tax_groups = {frozenset(c.tax_ids) for c in clusters if c.tax_ids}
    assert tax_groups == {frozenset({"00626079"}), frozenset({"85493271"})}

    # 舊名稱別名仍能連結無統編標案（無衝突目標時）
    alias_awards = [
        TenderAward(
            job_number="A1", unit_id="U", unit_name="H", title="T", award_date=20260101,
            award_amount=100, vendor_name="舊名照護社", vendor_tax_id="11223344",
        ),
        TenderAward(
            job_number="A2", unit_id="U", unit_name="H", title="T", award_date=20260102,
            award_amount=200, vendor_name="舊名照護社", vendor_tax_id=None,
        ),
    ]
    alias_comp = {
        "11223344": CompanyRecord(tax_id="11223344", legal_name="新名照護有限公司", entity_type="company")
    }
    alias_clusters = resolve_entities(alias_awards, alias_comp)
    assert len(alias_clusters) == 1
    assert alias_clusters[0].tender_count == 2

    # 超過 16 字的無統編實體不可因截斷前綴而撞號。
    long_awards = [
        TenderAward(
            job_number="L1", unit_id="U", unit_name="H", title="T", award_date=20260101,
            award_amount=10, vendor_name="財團法人台北市某超級長名稱照護機構甲院", vendor_tax_id=None,
        ),
        TenderAward(
            job_number="L2", unit_id="U", unit_name="H", title="T", award_date=20260102,
            award_amount=20, vendor_name="財團法人台北市某超級長名稱照護機構乙院", vendor_tax_id=None,
        ),
    ]
    long_clusters = resolve_entities(long_awards, {})
    assert len({c.cluster_id for c in long_clusters}) == 2

    # 報告所有欄位皆須遮蔽自然人身分證字號（含緊鄰中文）。
    leak_cluster = CanonicalEntityCluster(
        cluster_id="ent_A123456789",
        canonical_name="承攬人A123456789止",
        brand_stem="承攬人",
        aliases=["別名B234567890號", "舊名"],
        entity_types=["other"],
        edges=[
            EntityMatchEdge(
                left_key="k1", right_key="k2", method="normalized_name", score=0.95,
                rationale="名稱A123456789相同",
            )
        ],
    )
    md = render_entity_report_markdown([leak_cluster])
    assert "A123456789" not in md
    assert "B234567890" not in md
    assert "[REDACTED_ID]" in md


def test_fee_verifier_blocks_verified_without_provenance() -> None:
    ext = HospitalFeeExtraction(
        hospital_id="h1",
        hospital_name="測試醫院",
        extracted_at="2026-12-30T00:00:00Z",
        extractor_model="test",
        service_model="shared_integrated",
        evidence=[],
    )
    verified = FeeVerificationReport(
        hospital_id="h1",
        verdict="verified",
        verifier_model="test",
        verified_at="2026-12-30T00:00:00Z",
        summary="看起來沒問題",
    )
    assert reconcile_fee_verification(ext, verified).verdict == "needs_correction"

    unverifiable = verified.model_copy(update={"verdict": "unverifiable"})
    assert reconcile_fee_verification(ext, unverifiable).verdict == "unverifiable"


def test_judgment_triage_header_jid_and_labor_dispute() -> None:
    header = extract_party_header("被告 安康有限公司\n主　文\n原告之訴駁回。")
    assert "原告之訴駁回" not in header

    doc = JudgmentDocument(jid="CASE-1", full_text="被告 安康有限公司，因加班費爭議。")
    res = JudgmentTriageResult(
        jid="CASE-2",
        is_company_defendant=True,
        company_role="defendant",
        is_care_negligence_or_breach=True,
        dispute_category="labor_dispute",
        summary="誤判",
        evidence_quotes=[VerbatimQuote(quote="被告 安康有限公司", purpose="party_role")],
        confidence=0.8,
    )
    checked = verify_judgment_triage_result(doc, res)
    assert checked.quote_grounding_verified is False
    assert any("案件 ID 不符" in e for e in checked.grounding_errors)
    assert any("labor_dispute" in e for e in checked.grounding_errors)


def test_judicial_zip_bom_and_mohw_parsing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    zip_path = tmp_path / "cases.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        payload = json.dumps({"JID": "Z1", "JFULL": "測試裁判"}).encode("utf-8-sig")
        zf.writestr("case1.json", payload)
    docs = list(iter_judgments(zip_path))
    assert len(docs) == 1 and docs[0].jid == "Z1"

    csv_path = tmp_path / "mohw.csv"
    csv_path.write_text("醫院名稱,核定床數,每日最高自負額\n測試醫院,0,0\n", encoding="utf-8")
    rows = load_mohw_integrated_care(csv_path)
    assert rows[0].approved_beds == 0
    assert rows[0].max_daily_copay_ntd == 0

    fake_page = MagicMock()
    fake_page.extract_text.return_value = "範例醫院新竹分院 醫學中心 1,500元"
    fake_reader = MagicMock()
    fake_reader.pages = [fake_page]
    monkeypatch.setattr("hospital_care_guide.connectors.mohw.PdfReader", lambda _: fake_reader)
    pdf_rows = _extract_from_pdf(tmp_path / "dummy.pdf")
    assert pdf_rows[0].hospital_name == "範例醫院新竹分院"
    assert pdf_rows[0].max_daily_copay_ntd == 1500


def test_site_builder_privacy_and_output_validation(tmp_path: Path) -> None:
    for name, content, rule in [
        ("win1.json", r'{"p": "C:\Users\alice\file"}', "local_home_path"),
        ("win2.json", r'{"p": "C:\\Users\\alice\\file"}', "local_home_path"),
        ("id_cjk.txt", "身分證號A123456789止", "roc_national_id"),
    ]:
        sub = tmp_path / name.replace(".", "_")
        sub.mkdir()
        (sub / name).write_text(content, encoding="utf-8")
        with pytest.raises(ValueError, match=rule):
            assert_no_privacy_leaks(sub)

    # 非空且非產物目錄必須在刪除前就被拒絕。
    unsafe = tmp_path / "unsafe_dir"
    unsafe.mkdir()
    (unsafe / "keep.txt").write_text("do not delete", encoding="utf-8")
    with pytest.raises(ValueError, match="未識別"):
        build_static_site(output_dir=unsafe)
    assert (unsafe / "keep.txt").exists()

    # 隱私掃描失敗時，不可留下任何 rejected 輸出目錄。
    bad_fees = tmp_path / "fees"
    bad_fees.mkdir()
    (bad_fees / "bad.json").write_text(
        json.dumps(
            {
                "extraction": {
                    "hospital_id": "vghtpe",
                    "hospital_name": "測試",
                    "extracted_at": "2026-12-30T00:00:00Z",
                    "extractor_model": "test",
                    "notes": "leak A123456789",
                    "evidence": [],
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    rejected_out = tmp_path / "rejected_dist"
    with pytest.raises(ValueError, match="roc_national_id"):
        build_static_site(output_dir=rejected_out, fees_dir=bad_fees)
    assert not rejected_out.exists()


def test_cli_enrich_excludes_existing_and_creates_report_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    awards_path = tmp_path / "awards.json"
    awards_path.write_text(
        json.dumps(
            [
                {
                    "job_number": "1", "unit_id": "U", "unit_name": "H", "title": "T",
                    "award_date": 20260101, "award_amount": 900, "vendor_name": "甲",
                    "vendor_tax_id": "11111111",
                },
                {
                    "job_number": "2", "unit_id": "U", "unit_name": "H", "title": "T",
                    "award_date": 20260102, "award_amount": 500, "vendor_name": "乙",
                    "vendor_tax_id": "22222222",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    companies_out = tmp_path / "companies_local.json"
    companies_out.write_text(
        json.dumps(
            {"11111111": {"tax_id": "11111111", "legal_name": "甲", "entity_type": "company"}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    queried: list[str] = []

    class FakeClient:
        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def show_by_tax_id(self, tid: str) -> CompanyRecord:
            queried.append(tid)
            return CompanyRecord(tax_id=tid, legal_name="乙", entity_type="company")

    monkeypatch.setattr("hospital_care_guide.cli.TwCompanyClient", FakeClient)
    runner = CliRunner()
    res = runner.invoke(
        app,
        ["enrich-companies", "--awards-file", str(awards_path), "--output", str(companies_out), "--limit", "1"],
    )
    assert res.exit_code == 0, res.output
    assert queried == ["22222222"]

    nested_report = tmp_path / "new_dir" / "sub" / "report.md"
    nested_json = tmp_path / "clusters.json"
    res2 = runner.invoke(
        app,
        [
            "resolve-entities",
            "--awards-file", str(awards_path),
            "--companies-file", str(companies_out),
            "--output-json", str(nested_json),
            "--output-report", str(nested_report),
        ],
    )
    assert res2.exit_code == 0, res2.output
    assert nested_report.is_file()


def test_workflow_embedded_scripts_compile() -> None:
    expected_modules = {
        "src/hospital_care_guide/workflows/hospital_fee_workflow.py": (
            "hospital_care_guide.pipelines.fee_verifier"
        ),
        "src/hospital_care_guide/workflows/judgment_triage_workflow.py": (
            "hospital_care_guide.pipelines.judgment_triage"
        ),
    }
    for wf_rel, expected_module in expected_modules.items():
        src = Path(wf_rel).read_text(encoding="utf-8")
        assert "await " in src
        tree = ast.parse(src.replace("await ", ""))

        # 禁止再於 workflow 內透過 code = ... 拼裝內嵌 Python 腳本。
        assert not any(
            (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "code" for t in node.targets)
            )
            or (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "code"
            )
            for node in ast.walk(tree)
        ), f"{wf_rel} 不應保留內嵌 code 腳本變數"

        found_module_call = False
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "subprocess"
                and node.func.attr == "run"
                and node.args
                and isinstance(node.args[0], (ast.List, ast.Tuple))
            ):
                continue
            cmd_elts = [
                e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None
                for e in node.args[0].elts
            ]
            assert "-c" not in cmd_elts, f"{wf_rel} 不應再使用 python -c"
            for idx in range(len(cmd_elts) - 1):
                mod = cmd_elts[idx + 1]
                if (
                    cmd_elts[idx] == "-m"
                    and mod is not None
                    and mod.startswith("hospital_care_guide.pipelines.")
                    and mod == expected_module
                ):
                    found_module_call = True
        assert found_module_call, f"{wf_rel} 未透過 -m {expected_module} 呼叫模組 CLI"
