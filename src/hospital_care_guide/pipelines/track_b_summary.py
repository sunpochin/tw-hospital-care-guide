"""將 Track B 實體對齊群組轉為去個資的公開 JSON 摘要契約。"""

from __future__ import annotations

import re
from collections import Counter

from hospital_care_guide.schemas.entities import (
    CanonicalEntityCluster,
    CrossTrackHighlight,
    CrossTrackVendorMatch,
    EntityTypeCounts,
    ManualReviewCandidate,
    TopVendorSummary,
    TrackBPublicSummary,
    WdaStatusCounts,
)

# 獨立保留身分證字號遮罩規則，避免耦合正在重構的 entity_resolution.py 內部符號。
# 採用 ASCII 英數邊界，確保緊鄰中文字的證號也能被攔截遮蔽。
ROC_NATIONAL_ID_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z][12]\d{8}(?![A-Za-z0-9])")


def redact_personal_ids(text: str) -> str:
    """遮蔽文字中的台灣身分證字號格式。"""
    return ROC_NATIONAL_ID_RE.sub("[REDACTED_ID]", text)


def _sanitize_highlights(
    highlights: list[CrossTrackHighlight] | None,
) -> list[CrossTrackHighlight]:
    if not highlights:
        return []
    return [
        CrossTrackHighlight(
            hospital_id=redact_personal_ids(block.hospital_id),
            hospital_name=redact_personal_ids(block.hospital_name),
            source_label=redact_personal_ids(block.source_label),
            vendors=[
                CrossTrackVendorMatch(
                    pdf_name=redact_personal_ids(vendor.pdf_name),
                    tender_name=redact_personal_ids(vendor.tender_name),
                    note=redact_personal_ids(vendor.note),
                )
                for vendor in block.vendors
            ],
        )
        for block in highlights
    ]


def _sanitize_candidates(
    candidates: list[ManualReviewCandidate] | None,
) -> list[ManualReviewCandidate]:
    if not candidates:
        return []
    return [
        ManualReviewCandidate(
            group=redact_personal_ids(item.group),
            status=redact_personal_ids(item.status),
            detail=redact_personal_ids(item.detail),
        )
        for item in candidates
    ]


def build_track_b_public_summary(
    clusters: list[CanonicalEntityCluster],
    *,
    enriched_registry_count: int = 0,
    top_n: int = 15,
    cross_track_highlights: list[CrossTrackHighlight] | None = None,
    manual_review_candidates: list[ManualReviewCandidate] | None = None,
) -> TrackBPublicSummary:
    """從完整分群產生嚴格脫敏的公開摘要，絕不複製代表人、地址、別名與合併邊證據。"""
    if top_n < 0:
        raise ValueError("top_n 不可為負數")

    type_counter: Counter[str] = Counter()
    wda_counter: Counter[str] = Counter()
    multi_entity_clusters = 0
    total_award_amount_ntd = 0

    for cluster in clusters:
        if len(cluster.tax_ids) > 1 or len(cluster.aliases) > 1:
            multi_entity_clusters += 1
        total_award_amount_ntd += cluster.total_award_amount_ntd
        wda_counter[cluster.wda_status] += 1
        for entity_type in cluster.entity_types:
            type_counter[entity_type] += 1

    # 明確重新排序，確保即使呼叫端傳入未排序群組也能產出穩定的前 N 名清單。
    ranked = sorted(
        clusters,
        key=lambda c: (c.total_award_amount_ntd, c.tender_count, c.canonical_name),
        reverse=True,
    )
    top_vendors = [
        TopVendorSummary(
            name=redact_personal_ids(c.canonical_name),
            entity_type="/".join(c.entity_types) if c.entity_types else "other",
            tax_id=redact_personal_ids(", ".join(c.tax_ids) or "—"),
            tender_count=c.tender_count,
            total_award_amount_ntd=c.total_award_amount_ntd,
            wda_status=c.wda_status,
        )
        for c in ranked[:top_n]
    ]

    return TrackBPublicSummary(
        cluster_count=len(clusters),
        multi_entity_clusters=multi_entity_clusters,
        total_award_amount_ntd=total_award_amount_ntd,
        enriched_registry_count=enriched_registry_count,
        entity_types=EntityTypeCounts(
            company=type_counter.get("company", 0),
            business=type_counter.get("business", 0),
            cooperative=type_counter.get("cooperative", 0),
            other=type_counter.get("other", 0),
        ),
        wda_statuses=WdaStatusCounts(
            licensed_matched=wda_counter.get("licensed_matched", 0),
            unmatched_non_broker=wda_counter.get("unmatched_non_broker", 0),
            unmatched_company=wda_counter.get("unmatched_company", 0),
        ),
        top_vendors=top_vendors,
        cross_track_highlights=_sanitize_highlights(cross_track_highlights),
        manual_review_candidates=_sanitize_candidates(manual_review_candidates),
    )
