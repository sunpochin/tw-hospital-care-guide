"""測試實體正規化、Union-Find 分群 P/R=1.0、各合併規則與 WDA 狀態分類。"""

import json
from pathlib import Path
from typing import get_args

import pytest

from hospital_care_guide.pipelines import entity_report, entity_resolution
from hospital_care_guide.pipelines.entity_resolution import (
    EXACT_TAX_ID_POLICY,
    FUZZY_NAME_SAME_COUNTY_POLICY,
    MATCH_POLICIES,
    NORMALIZED_NAME_POLICY,
    PAIRWISE_MATCH_RULES,
    SHARED_REP_AND_ADDRESS_POLICY,
    SHARED_REP_BRAND_POLICY,
    MatchCandidate,
    _EntityNode,
    _LinkState,
    _match_exact_tax_id,
    _match_fuzzy_name_same_county,
    _match_normalized_name_group,
    _match_shared_rep_and_address,
    _match_shared_rep_brand,
    _try_link,
    _UnionFind,
    normalize_tw_address,
    normalize_tw_name,
    resolve_entities,
    strip_legal_shell,
)
from hospital_care_guide.schemas.entities import (
    CanonicalEntityCluster,
    CompanyRecord,
    EntityMatchEdge,
    TenderAward,
    WdaAgencyRecord,
)

FIXTURE = Path(__file__).resolve().parents[1] / "data/fixtures/sample_entities.json"


def _make_node(
    key: str,
    name: str,
    *,
    brand_stem: str | None = None,
    tax_ids: set[str] | None = None,
    reps: set[str] | None = None,
    buildings: set[str] | None = None,
    counties: set[str] | None = None,
) -> _EntityNode:
    stem, _ = strip_legal_shell(name)
    return _EntityNode(
        key=key,
        display_name=name,
        norm_name=normalize_tw_name(name),
        brand_stem=brand_stem if brand_stem is not None else stem,
        tax_ids=set(tax_ids or ()),
        representatives=set(reps or ()),
        building_keys=set(buildings or ()),
        counties=set(counties or ()),
    )


def test_name_and_shell_normalization() -> None:
    assert normalize_tw_name("臺灣臺北（安康）照顧") == "台灣台北安康照顧"
    stem, hint = strip_legal_shell("有限責任臺北市安康照顧服務勞動合作社")
    assert stem == "安康"
    assert hint == "cooperative"

    stem2, hint2 = strip_legal_shell("安康照顧服務有限公司")
    assert stem2 == "安康"
    assert hint2 == "company"


def test_address_building_key_ignores_neighborhood_and_floor() -> None:
    _, b1 = normalize_tw_address("花蓮縣花蓮市民政里範例七街12號1樓")
    _, b2 = normalize_tw_address("花蓮縣花蓮市範例七街12號3樓")
    assert b1 == b2 == "花蓮縣花蓮市範例七街12號"


def test_entity_resolution_fixture_exact_clusters_and_wda_status() -> None:
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    awards = [TenderAward.model_validate(a) for a in raw["awards"]]
    companies = {k: CompanyRecord.model_validate(v) for k, v in raw["companies"].items()}
    wda_records = [WdaAgencyRecord.model_validate(w) for w in raw["wda_records"]]

    clusters = resolve_entities(awards, companies, wda_records)
    actual_groups = {frozenset(c.tax_ids) for c in clusters}
    expected_groups = {frozenset(g) for g in raw["expected_groups"]}
    assert actual_groups == expected_groups

    by_tax = {tid: c for c in clusters for tid in c.tax_ids}
    # 同統編兩案合計金額
    assert by_tax["12345678"].tender_count == 3
    assert by_tax["12345678"].total_award_amount_ntd == 3200000 + 4100000 + 2800000
    # 確認 WDA 分類正確
    assert by_tax["55556666"].wda_status == "unmatched_non_broker"
    assert by_tax["67890123"].wda_status == "licensed_matched"
    assert by_tax["78901234"].wda_status == "unmatched_company"
    # 永欣與永達同負責人且同棟不同樓層必須合併
    assert by_tax["34567890"].cluster_id == by_tax["45678901"].cluster_id
    assert any(e.method == "shared_rep_and_address" for e in by_tax["34567890"].edges)
    # 合作社與公司同負責人且詞幹相似必須合併，且不可誤併無關的南方照護
    assert by_tax["12345678"].cluster_id == by_tax["23456789"].cluster_id
    assert by_tax["12345678"].cluster_id != by_tax["78901234"].cluster_id


def test_match_policies_explicitly_cover_all_edge_methods() -> None:
    expected_methods = set(get_args(EntityMatchEdge.model_fields["method"].annotation))
    declared = {p.method: p.forbid_tax_conflict for p in MATCH_POLICIES}
    assert set(declared.keys()) == expected_methods
    assert declared == {
        "exact_tax_id": False,
        "normalized_name": True,
        "shared_rep_and_address": False,
        "shared_rep_brand": False,
        "fuzzy_name_same_county": True,
    }
    assert [r.policy.method for r in PAIRWISE_MATCH_RULES] == [
        "shared_rep_and_address",
        "shared_rep_brand",
        "fuzzy_name_same_county",
    ]


def test_rule_exact_tax_id_and_policy_linking() -> None:
    nodes = {
        "a": _make_node("a", "安康照護", tax_ids={"11111111"}),
        "b": _make_node("b", "安康照護有限公司", tax_ids={"11111111"}),
        "c": _make_node("c", "他家照護有限公司", tax_ids={"22222222"}),
    }
    candidates = _match_exact_tax_id(["a", "b", "c"], nodes)
    assert len(candidates) == 1
    assert candidates[0].left_key == "a"
    assert candidates[0].right_key == "b"
    assert candidates[0].score == 1.0
    assert "11111111" in candidates[0].rationale

    state = _LinkState(
        uf=_UnionFind(["a", "b", "c"]),
        component_tax_ids={"a": {"11111111"}, "b": {"11111111"}, "c": {"22222222"}},
    )
    assert _try_link(state, candidates[0], EXACT_TAX_ID_POLICY) is True
    assert state.uf.find("a") == state.uf.find("b")
    assert state.edges[0].method == "exact_tax_id"


def test_rule_normalized_name_group_and_cross_alias_guard() -> None:
    roots = {"t1": "t1", "t2": "t2", "n1": "n1", "n2": "n2"}
    taxes = {
        "t1": frozenset({"11111111"}),
        "t2": frozenset({"22222222"}),
        "n1": frozenset(),
        "n2": frozenset(),
    }

    # 單一統編目標：缺統編彼此合併，且掛入唯一統編群組
    single_target = _match_normalized_name_group(
        "安康", ["n1", "n2", "t1"], root_of=roots.__getitem__, tax_ids_of=taxes.__getitem__
    )
    assert {(c.left_key, c.right_key) for c in single_target} == {("n1", "n2"), ("t1", "n1")}

    # 衝突統編目標：缺統編彼此仍合併，但不可掛入任一統編群組
    conflict_target = _match_normalized_name_group(
        "安康", ["n1", "n2", "t1", "t2"], root_of=roots.__getitem__, tax_ids_of=taxes.__getitem__
    )
    assert {(c.left_key, c.right_key) for c in conflict_target} == {("n1", "n2")}

    # 跨別名防誤歸屬：X 透過排序較前的別名 A 先併入 11111111 後，別名 B 不可再把 Y 併入 11111111
    nodes = {
        "11111111": _make_node("11111111", "A照護社", tax_ids={"11111111"}),
        "22222222": _make_node("22222222", "B照護社", tax_ids={"22222222"}),
        "x": _make_node("x", "A照護社"),
        "y": _make_node("y", "B照護社"),
    }
    nodes["x"].aliases.update({"A照護社", "B照護社"})
    uf, _ = entity_resolution._apply_matching_rules(sorted(nodes.keys()), nodes)
    assert uf.find("11111111") != uf.find("22222222")
    assert uf.find("x") == uf.find("11111111")
    assert uf.find("y") not in {uf.find("11111111"), uf.find("22222222")}


def test_rule_shared_rep_and_address_allows_distinct_tax_ids() -> None:
    a = _make_node("a", "永欣照護有限公司", tax_ids={"34567890"}, reps={"王小明"}, buildings={"台北市信義區市府路1號"})
    b = _make_node("b", "永達企業社", tax_ids={"45678901"}, reps={"王小明"}, buildings={"台北市信義區市府路1號"})
    c = _make_node("c", "他家企業社", tax_ids={"99999999"}, reps={"李大華"}, buildings={"台北市信義區市府路1號"})
    d = _make_node("d", "遠方企業社", tax_ids={"88888888"}, reps={"王小明"}, buildings={"高雄市苓雅區中正路2號"})

    match = _match_shared_rep_and_address(a, b)
    assert match is not None
    assert match.score == 0.92
    assert _match_shared_rep_and_address(a, c) is None
    assert _match_shared_rep_and_address(a, d) is None

    state = _LinkState(uf=_UnionFind(["a", "b"]), component_tax_ids={"a": {"34567890"}, "b": {"45678901"}})
    assert _try_link(state, match, SHARED_REP_AND_ADDRESS_POLICY) is True
    assert state.uf.find("a") == state.uf.find("b")


def test_rule_shared_rep_brand_thresholds_and_policy() -> None:
    a = _make_node("a", "安康照顧服務有限公司", brand_stem="安康照護", tax_ids={"12345678"}, reps={"陳美玲"})
    b = _make_node("b", "安康照顧勞動合作社", brand_stem="安康照顧", tax_ids={"23456789"}, reps={"陳美玲"})
    short = _make_node("s", "安有限公司", brand_stem="安", tax_ids={"33333333"}, reps={"陳美玲"})
    diff_brand = _make_node("d", "南方照顧有限公司", brand_stem="南方", tax_ids={"44444444"}, reps={"陳美玲"})
    diff_rep = _make_node("r", "安康照顧有限公司", brand_stem="安康照顧", tax_ids={"55555555"}, reps={"張三"})

    match = _match_shared_rep_brand(a, b)
    assert match is not None
    assert match.score == 0.88
    assert _match_shared_rep_brand(a, short) is None
    assert _match_shared_rep_brand(a, diff_brand) is None
    assert _match_shared_rep_brand(a, diff_rep) is None

    state = _LinkState(uf=_UnionFind(["a", "b"]), component_tax_ids={"a": {"12345678"}, "b": {"23456789"}})
    assert _try_link(state, match, SHARED_REP_BRAND_POLICY) is True
    assert state.uf.find("a") == state.uf.find("b")


def test_rule_fuzzy_name_same_county_thresholds_and_tax_conflict_guard() -> None:
    a = _make_node(
        "a", "測試安康照護有限公司", brand_stem="測試安康照護服務中心甲", tax_ids={"11111111"}, counties={"台北市"}
    )
    b = _make_node(
        "b", "測試安康照護有限公司", brand_stem="測試安康照護服務中心乙", tax_ids={"22222222"}, counties={"台北市"}
    )
    diff_county = _make_node(
        "c", "測試安康照護有限公司", brand_stem="測試安康照護服務中心乙", tax_ids={"33333333"}, counties={"新北市"}
    )
    short = _make_node("s", "安康有限公司", brand_stem="安康", tax_ids={"44444444"}, counties={"台北市"})
    low_sim = _make_node("l", "南方醫療有限公司", brand_stem="南方醫療", tax_ids={"55555555"}, counties={"台北市"})

    match = _match_fuzzy_name_same_county(a, b)
    assert match is not None
    # 11 字中 10 字相同：rapidfuzz ratio = 20 / 22 * 100
    assert match.score == pytest.approx((20.0 / 22.0) * 0.85)
    assert _match_fuzzy_name_same_county(a, diff_county) is None
    assert _match_fuzzy_name_same_county(a, short) is None
    assert _match_fuzzy_name_same_county(a, low_sim) is None

    # 衝突統編必須被擋下；缺統編對單一統編則可正常合併
    state = _LinkState(
        uf=_UnionFind(["a", "b", "x"]),
        component_tax_ids={"a": {"11111111"}, "b": {"22222222"}, "x": set()},
    )
    assert _try_link(state, match, FUZZY_NAME_SAME_COUNTY_POLICY) is False
    assert state.uf.find("a") != state.uf.find("b")
    assert state.edges == []

    taxless_match = MatchCandidate(left_key="a", right_key="x", score=0.8, rationale="測試")
    assert _try_link(state, taxless_match, FUZZY_NAME_SAME_COUNTY_POLICY) is True
    assert state.uf.find("a") == state.uf.find("x")
    assert state.component_tax_ids[state.uf.find("a")] == {"11111111"}


def test_try_link_forbid_tax_conflict_blocks_normalized_name() -> None:
    state = _LinkState(
        uf=_UnionFind(["a", "b"]),
        component_tax_ids={"a": {"11111111"}, "b": {"22222222"}},
    )
    candidate = MatchCandidate(left_key="a", right_key="b", score=0.95, rationale="同名")
    assert _try_link(state, candidate, NORMALIZED_NAME_POLICY) is False
    assert state.edges == []


def test_fuzzy_name_same_county_does_not_merge_conflicting_tax_ids() -> None:
    awards = [
        TenderAward(
            job_number="T1",
            unit_id="H1",
            unit_name="測試醫院",
            title="住院看護",
            award_date=20260101,
            vendor_name="測試照護有限公司",
            vendor_tax_id="11111111",
            award_amount=100000,
        ),
        TenderAward(
            job_number="T2",
            unit_id="H2",
            unit_name="測試醫院",
            title="住院看護",
            award_date=20260102,
            vendor_name="測試照護有限公司",
            vendor_tax_id="22222222",
            award_amount=200000,
        ),
    ]
    companies = {
        "11111111": CompanyRecord(
            tax_id="11111111",
            legal_name="測試照護有限公司",
            entity_type="company",
            representative="測試甲",
            address="台北市中正區測試路1號",
        ),
        "22222222": CompanyRecord(
            tax_id="22222222",
            legal_name="測試照護有限公司",
            entity_type="company",
            representative="測試乙",
            address="台北市信義區範例路99號",
        ),
    }

    clusters = resolve_entities(awards, companies)
    tax_groups = [set(c.tax_ids) for c in clusters if c.tax_ids]
    assert {"11111111"} in tax_groups
    assert {"22222222"} in tax_groups
    assert len(tax_groups) == 2


def test_entity_report_reexports_are_backward_compatible() -> None:
    assert entity_resolution.render_entity_report_markdown is entity_report.render_entity_report_markdown
    assert entity_resolution._redact_personal_ids is entity_report._redact_personal_ids
    assert entity_resolution.ROC_NATIONAL_ID_RE is entity_report.ROC_NATIONAL_ID_RE

    cluster = CanonicalEntityCluster(
        cluster_id="ent_A123456789",
        canonical_name="測試A123456789公司",
        brand_stem="測試",
        entity_types=["company"],
    )
    rendered = entity_resolution.render_entity_report_markdown([cluster])
    assert "A123456789" not in rendered
    assert "[REDACTED_ID]" in rendered
