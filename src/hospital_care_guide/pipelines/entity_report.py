"""實體對齊報告之 Markdown 產製與個資遮蔽工具。"""

from __future__ import annotations

import re
from collections import Counter

from hospital_care_guide.schemas.entities import CanonicalEntityCluster

# 與 site_builder 一致採 ASCII 邊界，避免緊鄰中文字的身分證字號漏網。
ROC_NATIONAL_ID_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z][12]\d{8}(?![A-Za-z0-9])")


def _redact_personal_ids(text: str) -> str:
    return ROC_NATIONAL_ID_RE.sub("[REDACTED_ID]", text)


def render_entity_report_markdown(clusters: list[CanonicalEntityCluster]) -> str:
    """產出人類好讀的實體對齊摘要報告。"""
    type_counter: Counter[str] = Counter()
    wda_counter: Counter[str] = Counter()
    multi_clusters = [c for c in clusters if len(c.tax_ids) > 1 or len(c.aliases) > 1]

    for c in clusters:
        wda_counter[c.wda_status] += 1
        for et in c.entity_types:
            type_counter[et] += 1

    lines = [
        "# 台灣照護標案廠商實體對齊報告",
        "",
        f"- 群組總數：**{len(clusters)}**",
        f"- 多實體／別名合併群組：**{len(multi_clusters)}**",
        f"- 標案總金額合計：**NT$ {sum(c.total_award_amount_ntd for c in clusters):,}**",
        "",
        "## 組織型態分佈",
        "",
        "| 型態 | 群組數 |",
        "| :--- | ---: |",
    ]
    for et in ("company", "business", "cooperative", "other"):
        lines.append(f"| `{et}` | {type_counter.get(et, 0)} |")

    lines.extend(
        [
            "",
            "## 勞動部評鑑對齊狀態",
            "",
            "| 狀態 | 群組數 | 說明 |",
            "| :--- | ---: | :--- |",
            f"| `licensed_matched` | {wda_counter.get('licensed_matched', 0)} | 命中私立就服機構許可／評鑑名冊 |",
            f"| `unmatched_non_broker` | {wda_counter.get('unmatched_non_broker', 0)} | 勞動合作社／商業行號等，本就不在外勞仲介名單 |",
            f"| `unmatched_company` | {wda_counter.get('unmatched_company', 0)} | 一般公司，未命中本次載入之評鑑名冊 |",
            "",
            "## 多實體合併群組明細",
            "",
        ]
    )

    if not multi_clusters:
        lines.append("_本次樣本未發現需跨統編或跨別名合併之群組。_")
    else:
        for c in multi_clusters:
            safe_name = _redact_personal_ids(c.canonical_name)
            safe_cid = _redact_personal_ids(c.cluster_id)
            safe_aliases = [_redact_personal_ids(a) for a in c.aliases]
            lines.append(f"### {safe_name} (`{safe_cid}`)")
            lines.append(f"- 統編：{', '.join(c.tax_ids) or '無'}")
            lines.append(f"- 別名：{', '.join(safe_aliases)}")
            lines.append(f"- 型態：{', '.join(c.entity_types)}")
            for e in c.edges:
                lines.append(f"  - `{e.method}` ({e.score}): {_redact_personal_ids(e.rationale)}")
            lines.append("")

    lines.extend(
        [
            "## 前 15 名得標廠商（依總決標金額）",
            "",
            "| 廠商 | 型態 | 統編 | 標案數 | 總決標金額 (NT$) | WDA 狀態 |",
            "| :--- | :--- | :--- | ---: | ---: | :--- |",
        ]
    )
    for c in clusters[:15]:
        tax_str = ", ".join(c.tax_ids) or "—"
        type_str = "/".join(c.entity_types)
        safe_name = _redact_personal_ids(c.canonical_name)
        lines.append(
            f"| {safe_name} | `{type_str}` | `{tax_str}` | {c.tender_count} | {c.total_award_amount_ntd:,} | `{c.wda_status}` |"
        )
    lines.append("")
    return "\n".join(lines)
