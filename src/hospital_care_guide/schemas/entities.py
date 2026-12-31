"""Track B：標案、商工／合作社登記、勞動部評鑑與實體對齊結構。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

EntityType = Literal["company", "business", "cooperative", "other"]
WdaStatus = Literal["licensed_matched", "unmatched_non_broker", "unmatched_company"]


class TenderAward(BaseModel):
    job_number: str
    unit_id: str
    unit_name: str
    title: str
    award_date: int
    award_amount: int | None = None
    budget_amount: int | None = None
    vendor_name: str
    vendor_tax_id: str | None = None
    tender_api_url: str | None = None


class CompanyRecord(BaseModel):
    tax_id: str
    legal_name: str
    entity_type: EntityType
    status: str | None = None
    representative: str | None = None
    directors: list[str] = Field(default_factory=list)
    address: str | None = None
    capital_ntd: int | None = None
    established_date: str | None = None
    business_items: list[str] = Field(default_factory=list)
    source_note: str | None = None


class WdaAgencyRecord(BaseModel):
    license_no: str | None = None
    agency_name: str
    tax_id: str | None = None
    county: str | None = None
    grade: str | None = None
    evaluation_year: str | None = None
    status: str | None = None


class EntityMatchEdge(BaseModel):
    """記錄每次合併兩筆紀錄的理由與權重，避免黑盒分群無法稽核。"""

    left_key: str
    right_key: str
    method: Literal[
        "exact_tax_id",
        "normalized_name",
        "shared_rep_and_address",
        "shared_rep_brand",
        "fuzzy_name_same_county",
    ]
    score: float
    rationale: str


class CanonicalEntityCluster(BaseModel):
    cluster_id: str
    canonical_name: str
    brand_stem: str
    tax_ids: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    entity_types: list[EntityType] = Field(default_factory=list)
    representatives: list[str] = Field(default_factory=list)
    addresses: list[str] = Field(default_factory=list)
    tender_count: int = 0
    total_award_amount_ntd: int = 0
    # 區分「非外勞仲介所以不在名單」與「一般公司卻漏掉」，解讀評鑑涵蓋率才不會失真。
    wda_status: Literal[
        "licensed_matched",
        "unmatched_non_broker",
        "unmatched_company",
    ] = "unmatched_non_broker"
    wda_records: list[WdaAgencyRecord] = Field(default_factory=list)
    edges: list[EntityMatchEdge] = Field(default_factory=list)


class EntityTypeCounts(BaseModel):
    """公開摘要的組織型態群組統計。"""

    model_config = ConfigDict(extra="forbid")

    company: int = Field(default=0, ge=0)
    business: int = Field(default=0, ge=0)
    cooperative: int = Field(default=0, ge=0)
    other: int = Field(default=0, ge=0)


class WdaStatusCounts(BaseModel):
    """公開摘要的勞動部評鑑對齊狀態統計。"""

    model_config = ConfigDict(extra="forbid")

    licensed_matched: int = Field(default=0, ge=0)
    unmatched_non_broker: int = Field(default=0, ge=0)
    unmatched_company: int = Field(default=0, ge=0)


class TopVendorSummary(BaseModel):
    """公開前 N 名得標廠商列，嚴格排除代表人、地址等個資欄位。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    # 合併群組可能橫跨多種組織型態（例如 company/cooperative），故保留斜線串接字串。
    entity_type: str
    tax_id: str
    tender_count: int = Field(ge=0)
    total_award_amount_ntd: int = Field(ge=0)
    wda_status: WdaStatus


class CrossTrackVendorMatch(BaseModel):
    """Track A 醫院公告與 Track B 公開標案之交叉印證廠商明細。"""

    model_config = ConfigDict(extra="forbid")

    pdf_name: str
    tender_name: str
    note: str


class CrossTrackHighlight(BaseModel):
    """以醫院為單位彙整的跨軌交叉印證亮點。"""

    model_config = ConfigDict(extra="forbid")

    hospital_id: str
    hospital_name: str
    source_label: str
    vendors: list[CrossTrackVendorMatch] = Field(default_factory=list)


class ManualReviewCandidate(BaseModel):
    """系統保守未自動合併、保留待人工複核的候選群組說明。"""

    model_config = ConfigDict(extra="forbid")

    group: str
    status: str
    detail: str


class TrackBPublicSummary(BaseModel):
    """去個資的 Track B 公開 JSON 契約，禁止任何未宣告欄位以避免誤帶自然人資料。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    cluster_count: int = Field(default=0, ge=0)
    multi_entity_clusters: int = Field(default=0, ge=0)
    total_award_amount_ntd: int = Field(default=0, ge=0)
    enriched_registry_count: int = Field(default=0, ge=0)
    entity_types: EntityTypeCounts = Field(default_factory=EntityTypeCounts)
    wda_statuses: WdaStatusCounts = Field(default_factory=WdaStatusCounts)
    top_vendors: list[TopVendorSummary] = Field(default_factory=list)
    cross_track_highlights: list[CrossTrackHighlight] = Field(default_factory=list)
    manual_review_candidates: list[ManualReviewCandidate] = Field(default_factory=list)
