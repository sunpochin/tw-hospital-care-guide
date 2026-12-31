"""跨資料集台灣照護廠商實體對齊（Union-Find + 可解釋邊證據）。"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from rapidfuzz import fuzz

# 維持既有匯入路徑 100% 向後相容，報告產製與個資遮蔽已移至 entity_report.py。
from hospital_care_guide.pipelines.entity_report import (
    ROC_NATIONAL_ID_RE as ROC_NATIONAL_ID_RE,
    _redact_personal_ids as _redact_personal_ids,
    render_entity_report_markdown as render_entity_report_markdown,
)
from hospital_care_guide.schemas.entities import (
    CanonicalEntityCluster,
    CompanyRecord,
    EntityMatchEdge,
    EntityType,
    TenderAward,
    WdaAgencyRecord,
)

TW_COUNTIES = (
    "台北市",
    "新北市",
    "桃園市",
    "台中市",
    "台南市",
    "高雄市",
    "基隆市",
    "新竹市",
    "嘉義市",
    "新竹縣",
    "苗栗縣",
    "彰化縣",
    "南投縣",
    "雲林縣",
    "嘉義縣",
    "屏東縣",
    "宜蘭縣",
    "花蓮縣",
    "台東縣",
    "澎湖縣",
    "金門縣",
    "連江縣",
)

COUNTY_PATTERN = "|".join(re.escape(c) for c in TW_COUNTIES)
PUNCT_RE = re.compile(r"[\s\-_.,，。、・·/\\()（）\[\]【】「」『』:：;；'\"`]+")
# 限定於區／市／鄉／鎮之後才剝除里村鄰，避免吃掉「花蓮市」或含「里」字的路名。
NEIGHBORHOOD_RE = re.compile(
    r"(?<=[區市鄉鎮])[\u4e00-\u9fff]{1,3}(?:里|村)(?!路|街|段)(?:\d+鄰)?|(?<=[區市鄉鎮里村])\d+鄰"
)
# 樓層清除須同時涵蓋阿拉伯數字與中文數字（如「三樓」），避免同棟不同層產生不同鍵值。
FLOOR_RE = re.compile(
    r"(?:地下[一二三四五六七八九十百\d]+(?:樓|層|F)|(?:B\d+|[一二三四五六七八九十百廿卅\d]+)[樓層F](?:之\d+)?(?:[-、之][一二三四五六七八九十百廿卅\d]+[樓層F]?)?).*$"
)

COOP_PREFIX_RE = re.compile(rf"^(?:有限責任|保證責任)(?:{COUNTY_PATTERN})?")
COUNTY_PREFIX_RE = re.compile(rf"^(?:{COUNTY_PATTERN})")

SHELL_SUFFIXES: tuple[tuple[str, EntityType], ...] = (
    ("照顧服務勞動合作社", "cooperative"),
    ("照護服務勞動合作社", "cooperative"),
    ("居家服務勞動合作社", "cooperative"),
    ("勞動合作社", "cooperative"),
    # 長詞綴優先，讓同品牌跨「有限公司」與「照顧服務勞動合作社」剝出對稱詞幹。
    ("照顧服務股份有限公司", "company"),
    ("照護服務股份有限公司", "company"),
    ("居家服務股份有限公司", "company"),
    ("照顧服務有限公司", "company"),
    ("照護服務有限公司", "company"),
    ("居家服務有限公司", "company"),
    ("股份有限公司", "company"),
    ("企業有限公司", "company"),
    ("有限公司", "company"),
    ("照顧服務社", "business"),
    ("人力仲介", "company"),
    ("企業社", "business"),
    ("工程行", "business"),
    ("實業社", "business"),
    ("商行", "business"),
    ("行號", "business"),
)

MatchMethod = Literal[
    "exact_tax_id",
    "normalized_name",
    "shared_rep_and_address",
    "shared_rep_brand",
    "fuzzy_name_same_county",
]


def normalize_tw_name(name: str) -> str:
    """NFKC 半形化、去標點空白並統一「臺→台」，避免異體字造成假性失配。"""
    text = unicodedata.normalize("NFKC", name or "")
    text = text.replace("臺灣", "台灣").replace("臺", "台")
    return PUNCT_RE.sub("", text).strip()


def strip_legal_shell(name: str) -> tuple[str, EntityType | None]:
    """剝除法律組織殼層與縣市前綴以取得核心品牌詞幹，並防呆避免過度剝除。"""
    norm = normalize_tw_name(name)
    hint: EntityType | None = None
    stem = norm

    coop_match = COOP_PREFIX_RE.match(stem)
    if coop_match:
        hint = "cooperative"
        candidate = stem[coop_match.end() :]
        if len(candidate) >= 2:
            stem = candidate

    for suffix, suffix_type in SHELL_SUFFIXES:
        if stem.endswith(suffix):
            candidate = stem[: -len(suffix)]
            if hint is None:
                hint = suffix_type
            # 若剝除後剩不到 2 個字，代表原名本身極短，保留較長結果避免誤併。
            if len(candidate) >= 2:
                stem = candidate
            break

    county_match = COUNTY_PREFIX_RE.match(stem)
    if county_match:
        candidate = stem[county_match.end() :]
        if len(candidate) >= 2:
            stem = candidate

    return stem, hint


def extract_county(address: str | None) -> str | None:
    if not address:
        return None
    norm = unicodedata.normalize("NFKC", address).replace("臺", "台")
    for county in TW_COUNTIES:
        if county in norm:
            return county
    return None


def normalize_tw_address(addr: str | None) -> tuple[str, str]:
    """回傳 (完整正規化地址, 去除里鄰與樓層後的建築物鍵)，方便抓同棟不同樓層關聯公司。"""
    if not addr:
        return "", ""
    norm = unicodedata.normalize("NFKC", addr).replace("臺灣", "台灣").replace("臺", "台")
    norm = re.sub(r"\s+", "", norm)
    # 去掉開頭五碼/三碼郵遞區號，防止同一地址因有無郵遞區號而對不上。
    norm = re.sub(r"^\d{3,6}", "", norm)
    without_neighborhood = NEIGHBORHOOD_RE.sub("", norm)
    building = FLOOR_RE.sub("", without_neighborhood)
    return norm, building


class _UnionFind:
    def __init__(self, keys: list[str]) -> None:
        self.parent = {k: k for k in keys}

    def find(self, x: str) -> str:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        if ra < rb:
            self.parent[rb] = ra
        else:
            self.parent[ra] = rb
        return True


@dataclass
class _EntityNode:
    key: str
    display_name: str
    norm_name: str
    brand_stem: str
    tax_ids: set[str] = field(default_factory=set)
    aliases: set[str] = field(default_factory=set)
    entity_types: set[EntityType] = field(default_factory=set)
    representatives: set[str] = field(default_factory=set)
    addresses: set[str] = field(default_factory=set)
    building_keys: set[str] = field(default_factory=set)
    counties: set[str] = field(default_factory=set)
    tender_count: int = 0
    total_award_amount_ntd: int = 0


@dataclass(frozen=True)
class LinkPolicy:
    """顯式宣告每條規則的合併政策；刻意不設預設值以防漏傳統編衝突保護。"""

    method: MatchMethod
    forbid_tax_conflict: bool


@dataclass(frozen=True)
class MatchCandidate:
    left_key: str
    right_key: str
    score: float
    rationale: str


PairwiseMatcher = Callable[[_EntityNode, _EntityNode], MatchCandidate | None]


@dataclass(frozen=True)
class MatchRule:
    """成對比對規則：綁定明確合併政策與純函式比對器。"""

    policy: LinkPolicy
    matcher: PairwiseMatcher


@dataclass
class _LinkState:
    uf: _UnionFind
    # 追蹤每個 Union-Find 連通分量累積的統編集合，防止缺統編節點橋接兩個不同統編。
    component_tax_ids: dict[str, set[str]]
    edges: list[EntityMatchEdge] = field(default_factory=list)


# 僅憑名稱或模糊相似度不可硬併不同統編；同統編或具備共同負責人證據則允許跨統編合併。
EXACT_TAX_ID_POLICY = LinkPolicy(method="exact_tax_id", forbid_tax_conflict=False)
NORMALIZED_NAME_POLICY = LinkPolicy(method="normalized_name", forbid_tax_conflict=True)
SHARED_REP_AND_ADDRESS_POLICY = LinkPolicy(
    method="shared_rep_and_address", forbid_tax_conflict=False
)
SHARED_REP_BRAND_POLICY = LinkPolicy(method="shared_rep_brand", forbid_tax_conflict=False)
FUZZY_NAME_SAME_COUNTY_POLICY = LinkPolicy(
    method="fuzzy_name_same_county", forbid_tax_conflict=True
)

MATCH_POLICIES: tuple[LinkPolicy, ...] = (
    EXACT_TAX_ID_POLICY,
    NORMALIZED_NAME_POLICY,
    SHARED_REP_AND_ADDRESS_POLICY,
    SHARED_REP_BRAND_POLICY,
    FUZZY_NAME_SAME_COUNTY_POLICY,
)


def _infer_type_from_name(name: str, hint: EntityType | None) -> EntityType:
    if hint:
        return hint
    norm = normalize_tw_name(name)
    if "合作社" in norm:
        return "cooperative"
    if "股份有限公司" in norm or "有限公司" in norm:
        return "company"
    if any(tok in norm for tok in ("企業社", "商行", "工程行", "實業社", "照顧服務社")):
        return "business"
    return "other"


def _get_or_create_node(
    nodes: dict[str, _EntityNode],
    key: str,
    raw_name: str,
    tax_id: str | None = None,
) -> _EntityNode:
    norm = normalize_tw_name(raw_name)
    stem, hint = strip_legal_shell(raw_name)
    if key not in nodes:
        nodes[key] = _EntityNode(
            key=key,
            display_name=raw_name.strip(),
            norm_name=norm,
            brand_stem=stem,
        )
    node = nodes[key]
    if raw_name.strip():
        node.aliases.add(raw_name.strip())
    if tax_id:
        node.tax_ids.add(tax_id)
    if not node.entity_types and raw_name.strip():
        node.entity_types.add(_infer_type_from_name(raw_name, hint))
    return node


def _apply_company_to_node(node: _EntityNode, comp: CompanyRecord) -> None:
    node.tax_ids.add(comp.tax_id)
    if comp.legal_name:
        node.display_name = comp.legal_name
        node.norm_name = normalize_tw_name(comp.legal_name)
        stem, _ = strip_legal_shell(comp.legal_name)
        node.brand_stem = stem
        node.aliases.add(comp.legal_name)
    node.entity_types.add(comp.entity_type)
    if comp.representative:
        node.representatives.add(normalize_tw_name(comp.representative))
    if comp.address:
        full_norm, building = normalize_tw_address(comp.address)
        if full_norm:
            node.addresses.add(comp.address.strip())
        if building:
            node.building_keys.add(building)
        if county := extract_county(comp.address):
            node.counties.add(county)


def _build_nodes(
    awards: list[TenderAward],
    company_map: dict[str, CompanyRecord],
) -> dict[str, _EntityNode]:
    """將商工登記與標案紀錄整理為正規化節點集合。"""
    nodes: dict[str, _EntityNode] = {}
    for tax_id, comp in company_map.items():
        node = _get_or_create_node(nodes, tax_id, comp.legal_name, tax_id)
        node.entity_types.clear()
        _apply_company_to_node(node, comp)

    for award in awards:
        key = (
            award.vendor_tax_id
            if award.vendor_tax_id
            else f"name:{normalize_tw_name(award.vendor_name)}"
        )
        node = _get_or_create_node(nodes, key, award.vendor_name, award.vendor_tax_id)
        if award.vendor_tax_id and award.vendor_tax_id in company_map:
            _apply_company_to_node(node, company_map[award.vendor_tax_id])
        node.tender_count += 1
        if award.award_amount:
            node.total_award_amount_ntd += award.award_amount
    return nodes


def _try_link(state: _LinkState, candidate: MatchCandidate, policy: LinkPolicy) -> bool:
    ra = state.uf.find(candidate.left_key)
    rb = state.uf.find(candidate.right_key)
    if ra == rb:
        return False
    ta = state.component_tax_ids[ra]
    tb = state.component_tax_ids[rb]
    if policy.forbid_tax_conflict and ta and tb and ta != tb:
        return False
    if state.uf.union(ra, rb):
        new_root = state.uf.find(ra)
        state.component_tax_ids[new_root] = ta | tb
        state.edges.append(
            EntityMatchEdge(
                left_key=candidate.left_key,
                right_key=candidate.right_key,
                method=policy.method,
                score=round(candidate.score, 4),
                rationale=candidate.rationale,
            )
        )
        return True
    return False


def _match_exact_tax_id(
    keys: list[str],
    nodes: dict[str, _EntityNode],
) -> list[MatchCandidate]:
    """規則 1：收集具相同統一編號的節點配對。"""
    tax_index: dict[str, list[str]] = defaultdict(list)
    for k in keys:
        for tid in sorted(nodes[k].tax_ids):
            tax_index[tid].append(k)
    candidates: list[MatchCandidate] = []
    for tid, group in tax_index.items():
        for other in group[1:]:
            candidates.append(
                MatchCandidate(
                    left_key=group[0],
                    right_key=other,
                    score=1.0,
                    rationale=f"相同統一編號 {tid}",
                )
            )
    return candidates


def _build_name_index(
    keys: list[str],
    nodes: dict[str, _EntityNode],
) -> dict[str, list[str]]:
    name_index: dict[str, list[str]] = defaultdict(list)
    for k in keys:
        indexed_names = {
            norm
            for raw in (nodes[k].norm_name, *nodes[k].aliases)
            if (norm := normalize_tw_name(raw))
        }
        for norm in sorted(indexed_names):
            name_index[norm].append(k)
    return name_index


def _match_normalized_name_group(
    norm_name: str,
    group: list[str],
    root_of: Callable[[str], str],
    tax_ids_of: Callable[[str], frozenset[str]],
) -> list[MatchCandidate]:
    """規則 2：僅合併缺統編節點與唯一對應統編目標，避免跨別名橋接衝突統編。"""
    tax_roots: dict[str, str] = {}
    taxless_keys: list[str] = []
    for k in group:
        root = root_of(k)
        if tax_ids_of(root):
            tax_roots.setdefault(root, k)
        else:
            taxless_keys.append(k)

    rationale = f"正規化名稱相同：{norm_name}"
    # 缺統編的同名節點彼此先合併，避免重複零散標案分裂。
    candidates = [
        MatchCandidate(
            left_key=taxless_keys[0],
            right_key=other,
            score=0.95,
            rationale=rationale,
        )
        for other in taxless_keys[1:]
    ]
    # 僅當該名稱唯一對應單一統編群組時，才把缺統編節點掛入該群組。
    if len(tax_roots) == 1 and taxless_keys:
        tax_rep = next(iter(tax_roots.values()))
        candidates.append(
            MatchCandidate(
                left_key=tax_rep,
                right_key=taxless_keys[0],
                score=0.95,
                rationale=rationale,
            )
        )
    return candidates


def _match_shared_rep_and_address(
    left: _EntityNode,
    right: _EntityNode,
) -> MatchCandidate | None:
    """規則 3：同負責人且同建築物鍵（忽略里鄰與樓層差異）。"""
    shared_reps = left.representatives & right.representatives
    shared_buildings = left.building_keys & right.building_keys
    if not (shared_reps and shared_buildings):
        return None
    rep = sorted(shared_reps)[0]
    bldg = sorted(shared_buildings)[0]
    return MatchCandidate(
        left_key=left.key,
        right_key=right.key,
        score=0.92,
        rationale=f"同負責人（{rep}）且同建築物（{bldg}）",
    )


def _match_shared_rep_brand(
    left: _EntityNode,
    right: _EntityNode,
) -> MatchCandidate | None:
    """規則 4：同負責人且核心品牌詞幹相似度達標。"""
    shared_reps = left.representatives & right.representatives
    if not (shared_reps and len(left.brand_stem) >= 2 and len(right.brand_stem) >= 2):
        return None
    ratio = fuzz.ratio(left.brand_stem, right.brand_stem)
    if ratio < 75:
        return None
    rep = sorted(shared_reps)[0]
    return MatchCandidate(
        left_key=left.key,
        right_key=right.key,
        score=0.88,
        rationale=f"同負責人（{rep}）且品牌詞幹相似度 {ratio:.0f}（{left.brand_stem} / {right.brand_stem}）",
    )


def _match_fuzzy_name_same_county(
    left: _EntityNode,
    right: _EntityNode,
) -> MatchCandidate | None:
    """規則 5：同縣市且品牌詞幹高度相似（實質合併仍受統編衝突保護限制）。"""
    shared_counties = left.counties & right.counties
    if not (shared_counties and len(left.brand_stem) >= 3 and len(right.brand_stem) >= 3):
        return None
    ratio = fuzz.ratio(left.brand_stem, right.brand_stem)
    if ratio < 90:
        return None
    county = sorted(shared_counties)[0]
    return MatchCandidate(
        left_key=left.key,
        right_key=right.key,
        score=(ratio / 100.0) * 0.85,
        rationale=f"同縣市（{county}）且品牌詞幹高度相似 {ratio:.0f}（{left.brand_stem} / {right.brand_stem}）",
    )


PAIRWISE_MATCH_RULES: tuple[MatchRule, ...] = (
    MatchRule(policy=SHARED_REP_AND_ADDRESS_POLICY, matcher=_match_shared_rep_and_address),
    MatchRule(policy=SHARED_REP_BRAND_POLICY, matcher=_match_shared_rep_brand),
    MatchRule(policy=FUZZY_NAME_SAME_COUNTY_POLICY, matcher=_match_fuzzy_name_same_county),
)


def _apply_matching_rules(
    keys: list[str],
    nodes: dict[str, _EntityNode],
) -> tuple[_UnionFind, list[EntityMatchEdge]]:
    """依序套用 5 條具顯式合併政策的比對規則，回傳 Union-Find 與邊證據。"""
    state = _LinkState(
        uf=_UnionFind(keys),
        component_tax_ids={k: set(nodes[k].tax_ids) for k in keys},
    )

    for candidate in _match_exact_tax_id(keys, nodes):
        _try_link(state, candidate, EXACT_TAX_ID_POLICY)

    # 逐名稱即時觀察當前連通分量統編，避免早一輪已掛統編的缺統編節點又在後續別名被誤判為未歸屬。
    for norm_name, group in sorted(_build_name_index(keys, nodes).items()):
        candidates = _match_normalized_name_group(
            norm_name,
            group,
            root_of=state.uf.find,
            tax_ids_of=lambda root: frozenset(state.component_tax_ids[root]),
        )
        for candidate in candidates:
            _try_link(state, candidate, NORMALIZED_NAME_POLICY)

    # 維持 pair-first 優先序：高強度規則命中即跳過同配對的較弱規則。
    for i, ka in enumerate(keys):
        na = nodes[ka]
        for kb in keys[i + 1 :]:
            if state.uf.find(ka) == state.uf.find(kb):
                continue
            nb = nodes[kb]
            for rule in PAIRWISE_MATCH_RULES:
                candidate = rule.matcher(na, nb)
                if candidate is not None:
                    _try_link(state, candidate, rule.policy)
                    break

    return state.uf, state.edges


def _build_clusters(
    keys: list[str],
    nodes: dict[str, _EntityNode],
    uf: _UnionFind,
    edges: list[EntityMatchEdge],
    wda_records: list[WdaAgencyRecord],
) -> list[CanonicalEntityCluster]:
    """彙整 Union-Find 分群、對齊勞動部評鑑名冊並產出確定性群組 ID。"""
    groups: dict[str, list[str]] = defaultdict(list)
    for k in keys:
        groups[uf.find(k)].append(k)

    # 建立 WDA 索引，支援統編或正規化名稱比對
    wda_by_tax: dict[str, list[WdaAgencyRecord]] = defaultdict(list)
    wda_by_name: dict[str, list[WdaAgencyRecord]] = defaultdict(list)
    for rec in wda_records:
        if rec.tax_id:
            wda_by_tax[rec.tax_id.strip()].append(rec)
        if norm := normalize_tw_name(rec.agency_name):
            wda_by_name[norm].append(rec)

    clusters: list[CanonicalEntityCluster] = []
    for root in sorted(groups.keys()):
        member_keys = sorted(groups[root])
        member_set = set(member_keys)
        tax_ids: set[str] = set()
        aliases: set[str] = set()
        entity_types: set[EntityType] = set()
        representatives: set[str] = set()
        addresses: set[str] = set()
        tender_count = 0
        total_amount = 0

        for mk in member_keys:
            node = nodes[mk]
            tax_ids.update(node.tax_ids)
            aliases.update(node.aliases)
            entity_types.update(node.entity_types)
            representatives.update(node.representatives)
            addresses.update(node.addresses)
            tender_count += node.tender_count
            total_amount += node.total_award_amount_ntd

        primary_node = max(
            (nodes[mk] for mk in member_keys),
            key=lambda n: (n.tender_count, n.total_award_amount_ntd, len(n.display_name)),
        )
        cluster_edges = [e for e in edges if e.left_key in member_set and e.right_key in member_set]

        matched_wda: list[WdaAgencyRecord] = []
        seen_wda_keys: set[tuple[str | None, str, str | None]] = set()
        for tid in tax_ids:
            for rec in wda_by_tax.get(tid, []):
                sig = (rec.license_no, rec.agency_name, rec.evaluation_year)
                if sig not in seen_wda_keys:
                    seen_wda_keys.add(sig)
                    matched_wda.append(rec)
        for alias in aliases:
            for rec in wda_by_name.get(normalize_tw_name(alias), []):
                sig = (rec.license_no, rec.agency_name, rec.evaluation_year)
                if sig not in seen_wda_keys:
                    seen_wda_keys.add(sig)
                    matched_wda.append(rec)

        if matched_wda:
            wda_status = "licensed_matched"
        elif entity_types and entity_types.issubset({"cooperative", "business", "other"}):
            wda_status = "unmatched_non_broker"
        else:
            wda_status = "unmatched_company"

        if tax_ids:
            cluster_id = f"ent_{sorted(tax_ids)[0]}"
        else:
            # 無統編群組改採完整正規化名稱雜湊，避免截斷前 16 字導致不同實體撞號。
            full_norm = normalize_tw_name(primary_node.display_name)
            digest = hashlib.sha256(full_norm.encode("utf-8")).hexdigest()[:12]
            cluster_id = f"ent_name_{digest}"

        clusters.append(
            CanonicalEntityCluster(
                cluster_id=cluster_id,
                canonical_name=primary_node.display_name,
                brand_stem=primary_node.brand_stem,
                tax_ids=sorted(tax_ids),
                aliases=sorted(aliases),
                entity_types=sorted(entity_types),
                representatives=sorted(representatives),
                addresses=sorted(addresses),
                tender_count=tender_count,
                total_award_amount_ntd=total_amount,
                wda_status=wda_status,
                wda_records=matched_wda,
                edges=cluster_edges,
            )
        )

    return sorted(
        clusters,
        key=lambda c: (c.total_award_amount_ntd, c.tender_count, c.canonical_name),
        reverse=True,
    )


def resolve_entities(
    awards: list[TenderAward],
    companies: dict[str, CompanyRecord] | list[CompanyRecord],
    wda_records: list[WdaAgencyRecord] | None = None,
) -> list[CanonicalEntityCluster]:
    """整合標案得標商、商工／合作社登記與勞動部評鑑名冊，產出可解釋分群。"""
    company_map: dict[str, CompanyRecord] = (
        {c.tax_id: c for c in companies} if isinstance(companies, list) else dict(companies)
    )
    nodes = _build_nodes(awards, company_map)
    # 排序確保每次執行分群 ID 與主代表名稱具備確定性。
    keys = sorted(nodes.keys())
    uf, edges = _apply_matching_rules(keys, nodes)
    return _build_clusters(keys, nodes, uf, edges, wda_records or [])
