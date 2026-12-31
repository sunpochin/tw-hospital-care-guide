"""測試 Track B 公開摘要 JSON 契約、脫敏規則與 CLI 同步輸出行為。"""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from hospital_care_guide import cli
from hospital_care_guide.pipelines.track_b_summary import build_track_b_public_summary
from hospital_care_guide.schemas.entities import (
    CanonicalEntityCluster,
    CompanyRecord,
    CrossTrackHighlight,
    CrossTrackVendorMatch,
    EntityMatchEdge,
    ManualReviewCandidate,
    TenderAward,
    TrackBPublicSummary,
    WdaAgencyRecord,
)
from hospital_care_guide.site_builder import assert_no_privacy_leaks


def test_build_track_b_public_summary_redacts_pii_and_ranks_vendors(
    tmp_path: Path,
) -> None:
    clusters = [
        CanonicalEntityCluster(
            cluster_id="ent_11111111",
            canonical_name="測試照護甲有限公司 證號A123456789止",
            brand_stem="測試照護甲",
            tax_ids=["11111111"],
            aliases=["敏感別名B234567890"],
            entity_types=["company"],
            representatives=["機密代表人王小明"],
            addresses=["台北市中正區機密路99號"],
            tender_count=2,
            total_award_amount_ntd=500000,
            wda_status="unmatched_company",
            wda_records=[
                WdaAgencyRecord(license_no="W001", agency_name="測試仲介", grade="A")
            ],
            edges=[
                EntityMatchEdge(
                    left_key="a",
                    right_key="b",
                    method="exact_tax_id",
                    score=1.0,
                    rationale="內含機密證號A123456789",
                )
            ],
        ),
        CanonicalEntityCluster(
            cluster_id="ent_22222222",
            canonical_name="測試照護乙合作社",
            brand_stem="測試照護乙",
            tax_ids=["22222222", "33333333"],
            aliases=["測試照護乙合作社", "測試照護乙分社"],
            entity_types=["company", "cooperative"],
            representatives=["另一位代表人"],
            addresses=["新北市板橋區秘密街1號"],
            tender_count=5,
            total_award_amount_ntd=1200000,
            wda_status="licensed_matched",
        ),
    ]

    summary = build_track_b_public_summary(
        clusters,
        enriched_registry_count=2,
        top_n=10,
        cross_track_highlights=[
            CrossTrackHighlight(
                hospital_id="vghtpe",
                hospital_name="測試醫院",
                source_label="公告 PDF",
                vendors=[
                    CrossTrackVendorMatch(
                        pdf_name="甲機構",
                        tender_name="測試照護甲有限公司",
                        note="備註含A123456789",
                    )
                ],
            )
        ],
        manual_review_candidates=[
            ManualReviewCandidate(
                group="候選組",
                status="待人工覆核",
                detail="細節含B234567890",
            )
        ],
    )

    assert summary.cluster_count == 2
    assert summary.multi_entity_clusters == 1
    assert summary.total_award_amount_ntd == 1700000
    assert summary.enriched_registry_count == 2
    assert summary.entity_types.company == 2
    assert summary.entity_types.cooperative == 1
    assert summary.wda_statuses.licensed_matched == 1
    assert summary.wda_statuses.unmatched_company == 1
    assert summary.top_vendors[0].tax_id == "22222222, 33333333"
    assert summary.top_vendors[0].entity_type == "company/cooperative"
    assert "[REDACTED_ID]" in summary.top_vendors[1].name
    assert "[REDACTED_ID]" in summary.cross_track_highlights[0].vendors[0].note
    assert "[REDACTED_ID]" in summary.manual_review_candidates[0].detail

    serialized = json.dumps(summary.model_dump(), ensure_ascii=False)
    for secret in (
        "機密代表人王小明",
        "另一位代表人",
        "台北市中正區機密路99號",
        "新北市板橋區秘密街1號",
        "敏感別名",
        "內含機密證號",
        "A123456789",
        "B234567890",
    ):
        assert secret not in serialized

    out_dir = tmp_path / "public_summary"
    out_dir.mkdir()
    (out_dir / "track_b_public_summary.json").write_text(serialized, encoding="utf-8")
    assert_no_privacy_leaks(out_dir)


def test_track_b_public_summary_rejects_extra_pii_fields() -> None:
    with pytest.raises(ValidationError):
        TrackBPublicSummary.model_validate(
            {
                "cluster_count": 1,
                "representatives": ["不該出現的代表人"],
            }
        )

    with pytest.raises(ValidationError):
        TrackBPublicSummary.model_validate(
            {
                "cluster_count": 1,
                "top_vendors": [
                    {
                        "name": "範例廠商",
                        "entity_type": "company",
                        "tax_id": "11111111",
                        "tender_count": 1,
                        "total_award_amount_ntd": 1000,
                        "wda_status": "unmatched_company",
                        "address": "不該出現的地址",
                    }
                ],
            }
        )


def test_committed_track_b_public_summary_contract_and_privacy(
    tmp_path: Path,
) -> None:
    summary_path = Path("data/processed/track_b_public_summary.json")
    raw_text = summary_path.read_text(encoding="utf-8")
    summary = TrackBPublicSummary.model_validate_json(raw_text)

    assert summary.cluster_count == 242
    assert summary.total_award_amount_ntd == 2889894398
    assert summary.enriched_registry_count >= 42
    assert len(summary.top_vendors) == 15
    assert len(summary.manual_review_candidates) == 3

    stage = tmp_path / "check"
    stage.mkdir()
    (stage / "track_b_public_summary.json").write_text(raw_text, encoding="utf-8")
    assert_no_privacy_leaks(stage)


def test_resolve_entities_cli_writes_public_summary_and_preserves_annotations(
    tmp_path: Path,
) -> None:
    awards_path = tmp_path / "awards.json"
    companies_path = tmp_path / "companies.json"
    out_clusters = tmp_path / "clusters.json"
    out_report = tmp_path / "report.md"
    out_summary = tmp_path / "track_b_public_summary.json"

    awards_path.write_text(
        json.dumps(
            [
                TenderAward(
                    job_number="J1",
                    unit_id="U1",
                    unit_name="測試醫院",
                    title="住院看護",
                    award_date=20260101,
                    award_amount=300000,
                    vendor_name="範例照護有限公司",
                    vendor_tax_id="12345678",
                ).model_dump()
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    companies_path.write_text(
        json.dumps(
            {
                "12345678": CompanyRecord(
                    tax_id="12345678",
                    legal_name="範例照護有限公司",
                    entity_type="company",
                    representative="不可外洩的代表人",
                    address="台北市信義區不可外洩路1號",
                ).model_dump()
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    prior = TrackBPublicSummary(
        cluster_count=99,
        cross_track_highlights=[
            CrossTrackHighlight(
                hospital_id="vghtpe",
                hospital_name="臺北榮民總醫院",
                source_label="官方 PDF",
                vendors=[
                    CrossTrackVendorMatch(
                        pdf_name="範例廠商",
                        tender_name="範例照護有限公司",
                        note="保留註記",
                    )
                ],
            )
        ],
        manual_review_candidates=[
            ManualReviewCandidate(
                group="保留候選組",
                status="待人工覆核",
                detail="保留說明",
            )
        ],
    )
    out_summary.write_text(
        json.dumps(prior.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    runner = CliRunner()
    res = runner.invoke(
        cli.app,
        [
            "resolve-entities",
            "--awards-file",
            str(awards_path),
            "--companies-file",
            str(companies_path),
            "--output-json",
            str(out_clusters),
            "--output-report",
            str(out_report),
            "--output-public-summary",
            str(out_summary),
        ],
    )
    assert res.exit_code == 0, res.output

    summary_text = out_summary.read_text(encoding="utf-8")
    summary = TrackBPublicSummary.model_validate_json(summary_text)
    assert summary.cluster_count == 1
    assert summary.enriched_registry_count == 1
    assert summary.total_award_amount_ntd == 300000
    assert len(summary.cross_track_highlights) == 1
    assert summary.cross_track_highlights[0].vendors[0].note == "保留註記"
    assert len(summary.manual_review_candidates) == 1
    assert summary.manual_review_candidates[0].group == "保留候選組"
    assert "不可外洩的代表人" not in summary_text
    assert "台北市信義區不可外洩路1號" not in summary_text


def test_build_track_b_public_summary_rejects_negative_top_n() -> None:
    with pytest.raises(ValueError, match="top_n"):
        build_track_b_public_summary([], top_n=-1)


def test_resolve_entities_custom_output_skips_default_public_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    awards_path = tmp_path / "awards.json"
    awards_path.write_text(
        json.dumps(
            [
                TenderAward(
                    job_number="J1",
                    unit_id="U1",
                    unit_name="測試醫院",
                    title="住院看護",
                    award_date=20260101,
                    award_amount=100000,
                    vendor_name="範例有限公司",
                    vendor_tax_id="12345678",
                ).model_dump()
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    runner = CliRunner()
    res = runner.invoke(
        cli.app,
        [
            "resolve-entities",
            "--awards-file",
            str(awards_path),
            "--output-json",
            str(tmp_path / "custom_clusters.json"),
            "--output-report",
            str(tmp_path / "custom_report.md"),
        ],
    )
    assert res.exit_code == 0, res.output
    assert not (tmp_path / "data" / "processed" / "track_b_public_summary.json").exists()
