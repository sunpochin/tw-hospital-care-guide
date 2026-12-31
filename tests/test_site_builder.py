"""測試靜態網站產生器與 fail-closed 隱私洩漏檢查閘門。"""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from hospital_care_guide.site_builder import (
    assert_no_privacy_leaks,
    build_static_site,
)


def test_build_static_site_outputs_expected_files_and_sanitized_data(
    tmp_path: Path,
) -> None:
    out = tmp_path / "dist"
    payload = build_static_site(output_dir=out)

    expected_files = [
        "index.html",
        "styles.css",
        "app.js",
        "_headers",
        "robots.txt",
        "data/site_data.json",
    ]
    for rel in expected_files:
        assert (out / rel).is_file(), f"缺少輸出檔 {rel}"

    loaded = json.loads((out / "data/site_data.json").read_text(encoding="utf-8"))
    assert loaded == payload
    assert len(loaded["hospitals"]) == 25

    by_id = {h["hospital_id"]: h for h in loaded["hospitals"]}
    assert by_id["vghtpe"]["verdict"] == "verified"
    assert by_id["vghtpe"]["fee_12h_ntd"] == 1800
    assert by_id["vghtpe"]["fee_24h_ntd"] == 3000
    assert len(by_id["vghtpe"]["cross_track_vendors"]) == 2
    assert by_id["cgmh_linkou"]["verdict"] == "verified"
    assert by_id["cgmh_linkou"]["service_model"] == "shared_integrated"
    # 多檔交叉佐證後，臺大醫院應通過獨立驗證。
    assert by_id["ntuh"]["verdict"] == "verified"
    assert by_id["ntuh"]["service_model"] == "shared_integrated"
    assert by_id["skh"]["verdict"] == "verified"
    assert by_id["skh"]["fee_12h_ntd"] == 1700
    assert by_id["skh"]["fee_24h_ntd"] == 2800
    assert by_id["tsgh"]["verdict"] == "unverifiable"

    # 不可將本機 artifact_path 輸出到任何公開證據物件。
    for hospital in loaded["hospitals"]:
        for ev in hospital["evidence"]:
            assert "artifact_path" not in ev

    assert loaded["track_b"]["cluster_count"] == 242
    assert loaded["track_b"]["enriched_registry_count"] >= 42
    assert len(loaded["track_b"]["manual_review_candidates"]) == 3
    assert len(loaded["track_b"]["top_vendors"]) == 15
    assert_no_privacy_leaks(out)


@pytest.mark.parametrize(
    ("filename", "content", "rule_name"),
    [
        ("index.html", "Contact SunPoChin for info", "username_sunpochin"),
        ("data.json", '{"path": "/Users/pac/codes/demo"}', "local_home_path"),
        ("data.json", '{"email": "someone@gmail.com"}', "gmail_address"),
        ("app.js", 'const url = "https://github.com/foo/bar";', "github_url"),
        ("report.txt", "id=A123456789", "roc_national_id"),
    ],
)
def test_assert_no_privacy_leaks_blocks_forbidden_patterns(
    tmp_path: Path,
    filename: str,
    content: str,
    rule_name: str,
) -> None:
    (tmp_path / filename).write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=rule_name):
        assert_no_privacy_leaks(tmp_path)


def test_build_static_site_rejects_unrelated_nonempty_dist_dir(tmp_path: Path) -> None:
    unrelated_dist = tmp_path / "dist"
    unrelated_dist.mkdir()
    sentinel = unrelated_dist / "unrelated.txt"
    sentinel.write_text("keep me", encoding="utf-8")

    with pytest.raises(ValueError, match="未識別為靜態網站產物"):
        build_static_site(output_dir=unrelated_dist)

    assert sentinel.read_text(encoding="utf-8") == "keep me"


def test_build_static_site_allows_rebuild_with_marker_file(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_static_site(output_dir=out)
    assert (out / ".hcg-site-marker").is_file()

    # 第二次建置應識別專屬標記檔並成功原子更新。
    build_static_site(output_dir=out)
    assert (out / ".hcg-site-marker").is_file()
    assert (out / "data" / "site_data.json").is_file()


def test_build_static_site_rejects_invalid_or_missing_track_b_summary(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing_summary.json"
    out_missing = tmp_path / "out_missing"
    with pytest.raises(FileNotFoundError):
        build_static_site(output_dir=out_missing, track_b_summary_path=missing)
    assert not out_missing.exists()

    invalid = tmp_path / "invalid_summary.json"
    invalid.write_text(
        json.dumps({"cluster_count": 1, "representatives": ["機密姓名"]}),
        encoding="utf-8",
    )
    out_invalid = tmp_path / "out_invalid"
    with pytest.raises(ValidationError):
        build_static_site(output_dir=out_invalid, track_b_summary_path=invalid)
    assert not out_invalid.exists()
