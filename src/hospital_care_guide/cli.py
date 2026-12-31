"""`hcg` 命令列工具：串接 Track A 與 Track B 所有確定性資料管線。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from hospital_care_guide.connectors.judicial import iter_judgments
from hospital_care_guide.connectors.pcc import PccClient
from hospital_care_guide.connectors.twcompany import TwCompanyClient
from hospital_care_guide.connectors.wda import load_wda_agencies
from hospital_care_guide.pipelines.entity_resolution import (
    render_entity_report_markdown,
    resolve_entities,
)
from hospital_care_guide.pipelines.fee_verifier import (
    reconcile_fee_verification,
    run_deterministic_fee_checks,
)
from hospital_care_guide.pipelines.judgment_triage import prefilter_judgment
from hospital_care_guide.pipelines.track_b_summary import build_track_b_public_summary
from hospital_care_guide.schemas.entities import (
    CanonicalEntityCluster,
    CompanyRecord,
    TenderAward,
    TrackBPublicSummary,
)
from hospital_care_guide.schemas.hospital_fees import (
    FeeVerificationReport,
    HospitalFeeExtraction,
)

app = typer.Typer(
    name="hcg",
    help="台灣醫院照護非結構化資料管線 CLI",
    no_args_is_help=True,
)
console = Console()


def _load_awards(path: Path) -> list[TenderAward]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [TenderAward.model_validate(item) for item in raw]


def _load_companies(path: Path) -> dict[str, CompanyRecord]:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        return {k: CompanyRecord.model_validate(v) for k, v in raw.items()}
    return {item["tax_id"]: CompanyRecord.model_validate(item) for item in raw}


@app.command("fetch-pcc")
def fetch_pcc(
    queries: str = typer.Option(
        "住院看護,病患看護",
        help="以逗號分隔的 PCC 標案標題關鍵字",
    ),
    max_pages: int = typer.Option(2, min=1, max=20, help="每個關鍵字最多抓取頁數"),
    output: Path = typer.Option(
        Path("data/processed/pcc_awards.json"),
        help="輸出的決標標案 JSON 路徑",
    ),
) -> None:
    """從 g0v / OpenFun 標案 API 抓取並快取看護相關決標紀錄。"""
    query_list = [q.strip() for q in queries.split(",") if q.strip()]
    with PccClient() as client:
        awards = client.fetch_awards(query_list, max_pages=max_pages)

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps([a.model_dump() for a in awards], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    unique_tax_ids = {a.vendor_tax_id for a in awards if a.vendor_tax_id}
    console.print(
        f"[green]已儲存 {len(awards)} 筆決標得標紀錄[/green]（含 {len(unique_tax_ids)} 組不重複統編）→ {output}"
    )


@app.command("enrich-companies")
def enrich_companies(
    awards_file: Path = typer.Option(
        Path("data/processed/pcc_awards.json"),
        help="輸入的決標標案 JSON 路徑",
    ),
    output: Path = typer.Option(
        Path("data/processed/companies_local.json"),
        help="輸出的完整本地商工／合作社登記 JSON 路徑（不進版控）",
    ),
    public_output: Optional[Path] = typer.Option(
        None,
        help="選填：同步輸出已移除代表人／董監事／地址的公開精簡 JSON（預設僅於輸出預設本地路徑時更新 data/processed/companies.json）",
    ),
    limit: int = typer.Option(35, min=1, help="本次最多查詢不重複統編筆數"),
) -> None:
    """以 OpenFun 台灣公司資料 API 補齊得標廠商的登記型態、代表人與地址。"""
    awards = _load_awards(awards_file)
    default_local = Path("data/processed/companies_local.json")
    existing = _load_companies(output)

    # 先排除已有快取的統編再套用 limit，避免每次重跑都卡在前幾大既有廠商而漏查新廠商。
    tax_amount: dict[str, int] = {}
    for award in awards:
        if award.vendor_tax_id:
            tax_amount[award.vendor_tax_id] = tax_amount.get(award.vendor_tax_id, 0) + (
                award.award_amount or 0
            )
    ordered_tax_ids = [
        tid
        for tid, _ in sorted(tax_amount.items(), key=lambda x: x[1], reverse=True)
        if tid not in existing
    ][:limit]

    fetched = 0
    with TwCompanyClient() as client:
        for tid in ordered_tax_ids:
            record = client.show_by_tax_id(tid)
            if record:
                existing[tid] = record
                fetched += 1

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {k: v.model_dump() for k, v in sorted(existing.items())},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    target_public = (
        public_output
        if public_output is not None
        else (Path("data/processed/companies.json") if output == default_local else None)
    )
    if target_public is not None:
        # 先讀既有公開快照再覆蓋本次新脫敏結果，避免全新 clone 跑 --limit 時縮減或清空已發布紀錄。
        # 注意不可把公開基線混入本地 existing 快取，以免壓掉尚未在本機補齊的統編查詢。
        prior_public = _load_companies(target_public)
        merged_public: dict[str, dict] = {}
        for source in (prior_public, existing):
            for k, v in source.items():
                # 公開版僅保留機構法人與筆數資訊，移除自然人代表人、董監事與完整登記地址。
                merged_public[k] = v.model_copy(
                    update={"representative": None, "directors": [], "address": None}
                ).model_dump()
        target_public.parent.mkdir(parents=True, exist_ok=True)
        target_public.write_text(
            json.dumps(dict(sorted(merged_public.items())), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    console.print(
        f"[green]新增查詢 {fetched} 筆[/green]，累積 {len(existing)} 筆廠商登記資料 → {output}"
    )


@app.command("resolve-entities")
def resolve_entities_cmd(
    awards_file: Path = typer.Option(
        Path("data/processed/pcc_awards.json"),
        help="決標標案 JSON 路徑",
    ),
    companies_file: Optional[Path] = typer.Option(
        None,
        help="商工／合作社登記 JSON 路徑（預設優先使用本地 companies_local.json，否則退回 companies.json）",
    ),
    wda_file: Optional[Path] = typer.Option(
        None,
        help="選填：data.gov.tw 下載之勞動部私立就服機構評鑑 CSV/JSON",
    ),
    output_json: Path = typer.Option(
        Path("data/processed/entity_clusters.json"),
        help="輸出的實體分群 JSON 路徑",
    ),
    output_report: Path = typer.Option(
        Path("data/processed/entity_resolution_report.md"),
        help="輸出的 Markdown 摘要報告路徑",
    ),
    output_public_summary: Optional[Path] = typer.Option(
        None,
        help="選填：輸出的去個資公開摘要 JSON 路徑（預設僅於輸出預設分群路徑時更新 data/processed/track_b_public_summary.json）",
    ),
) -> None:
    """執行跨資料集實體對齊，並產出可解釋分群、報告與去個資公開摘要 JSON。"""
    awards = _load_awards(awards_file)
    default_local = Path("data/processed/companies_local.json")
    default_clusters_output = Path("data/processed/entity_clusters.json")
    resolved_companies_file = (
        companies_file
        if companies_file is not None
        else (default_local if default_local.exists() else Path("data/processed/companies.json"))
    )
    companies = _load_companies(resolved_companies_file)
    wda_records = load_wda_agencies(wda_file) if wda_file and wda_file.exists() else []

    clusters = resolve_entities(awards, companies, wda_records)
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(
        json.dumps([c.model_dump() for c in clusters], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    output_report.parent.mkdir(parents=True, exist_ok=True)
    output_report.write_text(render_entity_report_markdown(clusters), encoding="utf-8")

    # 與 enrich-companies 採相同安全預設：改寫自訂 --output-json 時不可覆寫專案公開摘要快照。
    target_public_summary = (
        output_public_summary
        if output_public_summary is not None
        else (
            Path("data/processed/track_b_public_summary.json")
            if output_json == default_clusters_output
            else None
        )
    )
    if target_public_summary is not None:
        prior_highlights = []
        prior_candidates = []
        if target_public_summary.exists():
            # 保留既有人工維護的跨軌亮點與複核清單，避免重跑對齊時靜默清空。
            prior_summary = TrackBPublicSummary.model_validate_json(
                target_public_summary.read_text(encoding="utf-8")
            )
            prior_highlights = prior_summary.cross_track_highlights
            prior_candidates = prior_summary.manual_review_candidates

        public_summary = build_track_b_public_summary(
            clusters,
            enriched_registry_count=len(companies),
            cross_track_highlights=prior_highlights,
            manual_review_candidates=prior_candidates,
        )
        target_public_summary.parent.mkdir(parents=True, exist_ok=True)
        target_public_summary.write_text(
            json.dumps(public_summary.model_dump(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    multi = sum(1 for c in clusters if len(c.tax_ids) > 1 or len(c.aliases) > 1)
    console.print(
        f"[green]已完成實體對齊：{len(clusters)} 個群組（含 {multi} 個多實體／別名合併群組）[/green]"
    )
    summary_line = (
        f"\nPublic summary → {target_public_summary}" if target_public_summary is not None else ""
    )
    console.print(f"JSON → {output_json}\nReport → {output_report}{summary_line}")


@app.command("prefilter-judgments")
def prefilter_judgments_cmd(
    input_path: Path = typer.Option(
        ...,
        "--input",
        "--input-path",
        help="司法院裁判書開放資料（.json / .jsonl / .zip）",
    ),
    clusters_file: Path = typer.Option(
        Path("data/processed/entity_clusters.json"),
        help="實體對齊群組 JSON（不存在時改採空名單純關鍵字過濾）",
    ),
    output: Path = typer.Option(
        Path("data/processed/judgment_candidates.jsonl"),
        help="通過 Stage 1 預篩的候選判決 JSONL",
    ),
    limit: Optional[int] = typer.Option(
        None,
        min=1,
        help="選填：最多掃描筆數（適合試跑大型壓縮包）",
    ),
) -> None:
    """對司法院裁判書執行 Stage 1 確定性雜訊過濾，先刷掉車禍求償案件。"""
    clusters: list[CanonicalEntityCluster] = []
    if clusters_file.exists():
        raw_clusters = json.loads(clusters_file.read_text(encoding="utf-8"))
        clusters = [CanonicalEntityCluster.model_validate(c) for c in raw_clusters]

    total = 0
    sent = 0
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8") as fp:
        for doc in iter_judgments(input_path):
            total += 1
            res = prefilter_judgment(doc, clusters)
            if res.routing == "send_to_llm":
                sent += 1
                row = {"doc": doc.model_dump(), "prefilter": res.model_dump()}
                fp.write(json.dumps(row, ensure_ascii=False) + "\n")
            if limit and total >= limit:
                break

    dropped = total - sent
    reduction = (dropped / total * 100.0) if total else 0.0
    console.print(
        f"[green]掃描 {total} 筆裁判書[/green]：送交 LLM [bold]{sent}[/bold] 筆、濾除雜訊 [bold]{dropped}[/bold] 筆（降噪率 {reduction:.1f}%）→ {output}"
    )


@app.command("verify-fees")
def verify_fees_cmd(
    fees_dir: Path = typer.Option(
        Path("data/processed/hospital_fees"),
        help="存放 Track A 醫院收費萃取與驗證 JSON 的目錄",
    ),
) -> None:
    """對已產出的醫院收費表 JSON 執行確定性檢核並印出總表。"""
    if not fees_dir.exists():
        console.print(f"[yellow]尚無收費資料目錄：{fees_dir}[/yellow]")
        return

    files = sorted(fees_dir.glob("*.json"))
    if not files:
        console.print(f"[yellow]目錄內尚無 JSON 檔：{fees_dir}[/yellow]")
        return

    table = Table(title="Track A 醫院看護收費表檢核摘要")
    table.add_column("醫院", style="cyan")
    table.add_column("12h")
    table.add_column("24h")
    table.add_column("伙食費")
    table.add_column("春節規則")
    table.add_column("判定", style="bold")
    table.add_column("確定性警告")

    for path in files:
        bundle = json.loads(path.read_text(encoding="utf-8"))
        extraction = HospitalFeeExtraction.model_validate(bundle["extraction"])
        raw_verif = bundle.get("verification")
        det_warnings = run_deterministic_fee_checks(extraction)
        if raw_verif:
            verif = reconcile_fee_verification(
                extraction, FeeVerificationReport.model_validate(raw_verif)
            )
            verdict = verif.verdict
            det_warnings = verif.deterministic_warnings
        else:
            verdict = "unverified"

        cny = extraction.cny_surcharge
        cny_label = (
            f"x{cny.multiplier}"
            if cny.rule_type == "multiplier" and cny.multiplier
            else (f"+{cny.flat_add_ntd}" if cny.rule_type == "flat_add" and cny.flat_add_ntd else cny.rule_type)
        )
        color = {"verified": "green", "needs_correction": "red", "unverifiable": "yellow"}.get(
            verdict, "white"
        )
        table.add_row(
            extraction.hospital_name,
            str(extraction.fee_12h_ntd) if extraction.fee_12h_ntd is not None else "—",
            str(extraction.fee_24h_ntd) if extraction.fee_24h_ntd is not None else "—",
            str(extraction.meal_fee_ntd) if extraction.meal_fee_ntd is not None else "—",
            cny_label,
            f"[{color}]{verdict}[/{color}]",
            "; ".join(det_warnings[:2]) if det_warnings else "OK",
        )

    console.print(table)


@app.command("build-site")
def build_site_cmd(
    output: Path = typer.Option(
        Path("site/dist"),
        "--output",
        help="輸出的靜態網站目錄路徑",
    ),
) -> None:
    """建置去識別化靜態網站並強制執行隱私洩漏檢查。"""
    from hospital_care_guide.site_builder import build_static_site

    payload = build_static_site(output_dir=output)
    kpis = payload["kpis"]
    console.print(
        f"[green]已建置靜態網站[/green] → {output}（涵蓋 {kpis['covered_hospitals']}/{kpis['total_target_hospitals']} 家醫院，已驗證 {kpis['verified_hospitals']} 家，隱私檢查通過）"
    )


if __name__ == "__main__":
    app()
