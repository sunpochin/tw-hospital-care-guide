"""測試靜態網站產生器與 fail-closed 隱私洩漏檢查閘門。"""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import ValidationError

from hospital_care_guide.site_builder import (
    assert_no_privacy_leaks,
    build_site_payload,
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
        assert "feedback_url" in hospital
        parsed_feedback = urlsplit(hospital["feedback_url"])
        assert parsed_feedback.scheme == "https"
        assert parsed_feedback.netloc == "github.com"
        assert parsed_feedback.path == "/sunpochin/tw-hospital-care-guide/issues/new"
        query = parse_qs(parsed_feedback.query)
        expected_label = f"{hospital['name']} ({hospital['hospital_id']})"
        assert query["template"] == ["hospital-fee.yml"]
        assert query["title"] == [f"[Fee] {expected_label}"]
        assert query["hospital"] == [expected_label]
        for ev in hospital["evidence"]:
            assert "artifact_path" not in ev

    vghtpe_query = parse_qs(urlsplit(by_id["vghtpe"]["feedback_url"]).query)
    assert vghtpe_query["source_url"] == [by_id["vghtpe"]["evidence"][0]["source_url"]]
    tsgh_query = parse_qs(urlsplit(by_id["tsgh"]["feedback_url"]).query)
    assert "source_url" not in tsgh_query

    pending_hospital = next(h for h in loaded["hospitals"] if h["status"] == "pending")
    pending_query = parse_qs(urlsplit(pending_hospital["feedback_url"]).query)
    assert "source_url" not in pending_query

    # 確認前端腳本具備外部安全連結屬性，避免退回同分頁或洩漏 opener。
    app_js = (out / "app.js").read_text(encoding="utf-8")
    assert "feedback-link" in app_js
    assert 'feedbackLink.target = "_blank"' in app_js
    assert 'feedbackLink.rel = "noopener noreferrer"' in app_js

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
    assert (out / ".hcg-site-marker").read_bytes() == b"tw-hospital-care-guide-static-site\n"

    # 第二次建置應識別專屬標記檔並成功原子更新。
    build_static_site(output_dir=out)
    assert (out / ".hcg-site-marker").read_bytes() == b"tw-hospital-care-guide-static-site\n"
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


@pytest.mark.parametrize(
    "marker_content",
    [
        None,
        b"",
        b"not a generated site marker",
        b"\xff",
        b"tw-hospital-care-guide-static-site\r\n",
        b"tw-hospital-care-guide-static-site\nextra",
    ],
)
def test_build_static_site_rejects_legacy_files_without_exact_marker(
    tmp_path: Path, marker_content: bytes | None
) -> None:
    out = tmp_path / "dist"
    (out / "data").mkdir(parents=True)
    files = {
        "index.html": b"unrelated index",
        "_headers": b"unrelated headers",
        "data/site_data.json": b"unrelated data",
        "unrelated.txt": b"keep me",
    }
    if marker_content is not None:
        files[".hcg-site-marker"] = marker_content
    for name, content in files.items():
        (out / name).write_bytes(content)

    with pytest.raises(ValueError, match="未識別為靜態網站產物"):
        build_static_site(output_dir=out)

    assert {
        path.relative_to(out).as_posix(): path.read_bytes()
        for path in out.rglob("*")
        if path.is_file()
    } == files


def test_build_static_site_rejects_symlink_marker(tmp_path: Path) -> None:
    out = tmp_path / "dist"
    out.mkdir()
    sentinel = out / "unrelated.txt"
    sentinel.write_bytes(b"keep me")
    marker_target = tmp_path / "marker"
    marker_target.write_bytes(b"tw-hospital-care-guide-static-site\n")
    marker = out / ".hcg-site-marker"
    try:
        marker.symlink_to(marker_target)
    except (OSError, NotImplementedError):
        pytest.skip("此環境無法建立符號連結")

    with pytest.raises(ValueError, match="未識別為靜態網站產物"):
        build_static_site(output_dir=out)

    assert sentinel.read_bytes() == b"keep me"
    assert marker.is_symlink()
    assert marker.resolve() == marker_target.resolve()
    assert marker_target.read_bytes() == b"tw-hospital-care-guide-static-site\n"


def test_build_static_site_rejects_directory_marker(tmp_path: Path) -> None:
    out = tmp_path / "dist"
    marker = out / ".hcg-site-marker"
    marker.mkdir(parents=True)
    sentinel = marker / "unrelated.txt"
    sentinel.write_bytes(b"keep me")

    with pytest.raises(ValueError, match="未識別為靜態網站產物"):
        build_static_site(output_dir=out)

    assert sentinel.read_bytes() == b"keep me"
    assert marker.is_dir()


def test_build_static_site_allows_empty_output_directory(tmp_path: Path) -> None:
    out = tmp_path / "dist"
    out.mkdir()

    build_static_site(output_dir=out)

    assert (out / ".hcg-site-marker").read_bytes() == b"tw-hospital-care-guide-static-site\n"
    assert (out / "index.html").is_file()


def test_build_static_site_rejects_unreadable_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "dist"
    out.mkdir()
    marker = out / ".hcg-site-marker"
    marker.write_bytes(b"tw-hospital-care-guide-static-site\n")
    sentinel = out / "unrelated.txt"
    sentinel.write_bytes(b"keep me")
    original_open = Path.open

    def fail_on_marker(path: Path, *args, **kwargs):
        if path == marker:
            raise PermissionError("marker cannot be read")
        return original_open(path, *args, **kwargs)

    # 模擬讀取權限錯誤，避免依賴執行者（例如 root）的檔案權限。
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fail_on_marker)
        with pytest.raises(ValueError, match="未識別為靜態網站產物"):
            build_static_site(output_dir=out)

    assert sentinel.read_bytes() == b"keep me"
    assert marker.read_bytes() == b"tw-hospital-care-guide-static-site\n"


def test_feedback_url_encodes_metadata_and_skips_unsafe_source_urls(
    tmp_path: Path,
) -> None:
    targets_path = tmp_path / "targets.json"
    targets_path.write_text(
        json.dumps(
            [
                {
                    "hospital_id": "demo_unsafe",
                    "name": "測試醫院 & 分院=甲",
                    "level": "區域醫院",
                    "county": "臺北市",
                    "official_domain": "example.org.tw",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    fees_dir = tmp_path / "fees"
    fees_dir.mkdir()
    (fees_dir / "demo_unsafe.json").write_text(
        json.dumps(
            {
                "extraction": {
                    "hospital_id": "demo_unsafe",
                    "hospital_name": "測試醫院 & 分院=甲",
                    "extracted_at": "2026-12-30T00:00:00Z",
                    "extractor_model": "test",
                    "evidence": [
                        {
                            "source_url": "javascript:alert(1)",
                            "artifact_type": "html",
                            "verbatim_quote": "測試引句",
                        },
                        {
                            "source_url": "https://example.org.tw/fees?dept=a&b=1",
                            "artifact_type": "html",
                            "verbatim_quote": "測試引句二",
                        },
                    ],
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    payload = build_site_payload(targets_path=targets_path, fees_dir=fees_dir)
    feedback_url = payload["hospitals"][0]["feedback_url"]
    parsed = urlsplit(feedback_url)
    # 確保特殊字元與中文已完整進行 URL 編碼，不可直接夾帶未編碼的 & 或空白。
    assert "測試醫院" not in parsed.query
    query = parse_qs(parsed.query)
    assert query["title"] == ["[Fee] 測試醫院 & 分院=甲 (demo_unsafe)"]
    assert query["hospital"] == ["測試醫院 & 分院=甲 (demo_unsafe)"]
    assert query["source_url"] == ["https://example.org.tw/fees?dept=a&b=1"]


def test_assert_no_privacy_leaks_allows_only_exact_feedback_endpoint(
    tmp_path: Path,
) -> None:
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    (allowed_dir / "data.json").write_text(
        json.dumps(
            {
                "feedback_url": (
                    "https://github.com/sunpochin/tw-hospital-care-guide/issues/new"
                    "?template=hospital-fee.yml&title=%5BFee%5D+Test+%28demo%29"
                )
            }
        ),
        encoding="utf-8",
    )
    assert_no_privacy_leaks(allowed_dir)

    for idx, (bad_content, expected_rule) in enumerate(
        [
            (
                "https://github.com/sunpochin/tw-hospital-care-guide",
                "username_sunpochin",
            ),
            (
                "https://github.com/sunpochin/tw-hospital-care-guide/issues/new?template=other.yml",
                "username_sunpochin",
            ),
            (
                "https://github.com/sunpochin/tw-hospital-care-guide/issues/new?template=hospital-fee.yml&hospital=sunpochin",
                "username_sunpochin",
            ),
            (
                "https://github.com/sunpochin/tw-hospital-care-guide/issues/new?template=hospital-fee.yml&hospital=A123456789",
                "roc_national_id",
            ),
        ]
    ):
        bad_dir = tmp_path / f"bad_{idx}"
        bad_dir.mkdir()
        (bad_dir / "data.json").write_text(bad_content, encoding="utf-8")
        with pytest.raises(ValueError, match=expected_rule):
            assert_no_privacy_leaks(bad_dir)
