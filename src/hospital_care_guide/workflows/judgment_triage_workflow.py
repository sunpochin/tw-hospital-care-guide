"""Track B Antigravity 多代理工作流：裁判書撈針分類 → 獨立稽核 → 確定性引句落地驗證。

執行方式（透過 run_workflow 工具）：
  Args={"input_path": "data/processed/judgment_candidates.jsonl", "max_tokens": 350000, "max_seconds": 480}
"""

import json
import subprocess
from pathlib import Path

ROOT = Path(WORKSPACES[0]) if WORKSPACES else Path.cwd()
INPUT_PATH = ROOT / (args.get("input_path") or "data/processed/judgment_candidates.jsonl")
OUT_PATH = ROOT / (args.get("output_path") or "data/processed/judgment_triage_results.json")
MAX_TOKENS = int(args.get("max_tokens") or 350_000)
MAX_SECONDS = int(args.get("max_seconds") or 480)
MAX_ITEMS = int(args.get("max_items") or 20)
MAX_PROMPT_CHARS = 12000

TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "jid": {"type": "string"},
        "vendor_cluster_id": {"type": ["string", "null"]},
        "vendor_name_matched": {"type": ["string", "null"]},
        "is_company_defendant": {"type": "boolean"},
        "company_role": {"type": "string", "enum": ["defendant", "plaintiff", "third_party", "mentioned_only", "none"]},
        "is_care_negligence_or_breach": {"type": "boolean"},
        "dispute_category": {
            "type": "string",
            "enum": [
                "traffic_accident_fee_claim",
                "care_negligence_injury",
                "care_contract_breach",
                "labor_dispute",
                "other_unrelated",
            ],
        },
        "summary": {"type": "string"},
        "evidence_quotes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "quote": {"type": "string"},
                    "purpose": {"type": "string", "enum": ["party_role", "negligence_fact", "outcome", "noise_evidence"]},
                },
                "required": ["quote", "purpose"],
            },
        },
        "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "input_truncated": {"type": "boolean"},
        "needs_manual_review": {"type": "boolean"},
        "quote_grounding_verified": {"type": "boolean"},
        "grounding_errors": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "jid", "vendor_cluster_id", "vendor_name_matched", "is_company_defendant",
        "company_role", "is_care_negligence_or_breach", "dispute_category",
        "summary", "evidence_quotes", "confidence",
    ],
}

candidates = []
if INPUT_PATH.exists():
    for line in INPUT_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip():
            candidates.append(json.loads(line))
candidates = candidates[:MAX_ITEMS]

if not candidates:
    log(f"找不到候選裁判書：{INPUT_PATH}")
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text("[]", encoding="utf-8")
else:
    async def triage_one(item: dict) -> dict:
        doc = item["doc"]
        pf = item["prefilter"]
        full_text = doc["full_text"]
        truncated = len(full_text) > MAX_PROMPT_CHARS
        truncation_notice = (
            f"\n⚠️ 原文總長 {len(full_text):,} 字，已超過單次上限 {MAX_PROMPT_CHARS:,} 字而截斷；"
            "請勿做出未標註的人工免審結論，後續確定性驗證會標記為須人工覆核。\n"
            if truncated
            else ""
        )
        prompt = f"""你是台灣民事／刑事裁判書分類分析師。請判斷這篇判決書是否屬於「看護公司／照顧服務勞動合作社／照服員之照護疏失或委任違約」爭議，而不是單純的車禍求償看護費。

- `jid`: `{doc["jid"]}`
- Stage 1 預篩命中廠商：{pf.get("matched_names")}（cluster_ids: {pf.get("matched_cluster_ids")}）{truncation_notice}
- 判決全文：
```
{full_text[:MAX_PROMPT_CHARS]}
```

嚴格規則：
1. 每筆判斷**必須附上原文逐字複製的 `evidence_quotes`**（不可改寫或濃縮，後面會做確定性子字串比對）。
2. 若公司只是收據上的開發票單位（如車禍原告向肇事者請求看護費），`is_company_defendant` 必須是 `false`、`company_role` 設 `"mentioned_only"`、`dispute_category` 設 `"traffic_accident_fee_claim"`。
3. 若公司是被告但案由為勞資加班費糾紛，`is_company_defendant=true`、`is_care_negligence_or_breach=false`、`dispute_category="labor_dispute"`。
4. 完成後呼叫 `finish` 回傳 JSON。"""
        result = await agent(prompt, schema=TRIAGE_SCHEMA, role=f"Triage {doc['jid']}", model="flash")

        # 對陽性案件派發零歷史上下文的獨立稽核員二次覆核，防止誤報與幻覺。
        if result["is_care_negligence_or_breach"] or result["is_company_defendant"]:
            audit_prompt = f"""你是獨立的判決書稽核員。請對照原文重新核對以下初判結果，特別檢查「公司是否真的為被告」與「案由是否真的為照護疏失／違約而非車禍或勞資糾紛」，並確認每段 `evidence_quotes` 為原文逐字內容。

- `jid`: `{doc["jid"]}`{truncation_notice}
- 原文：
```
{full_text[:MAX_PROMPT_CHARS]}
```
- 初判結果：
```json
{json.dumps(result, ensure_ascii=False, indent=2)}
```

若無誤保留原值，若有誤修正後呼叫 `finish` 回傳最終 JSON。"""
            result = await agent(audit_prompt, schema=TRIAGE_SCHEMA, role=f"Audit {doc['jid']}", model="inherit")

        return {"doc": doc, "result": result, "input_truncated": truncated}

    phase("Track B Judgment LLM Triage & Independent Audit")
    triaged_pairs = await with_budget(
        lambda: parallel(candidates, triage_one),
        max_tokens=MAX_TOKENS,
        max_agents=len(candidates) * 2,
        max_seconds=MAX_SECONDS,
    )

    # 最後透過專案內確定性引句落地驗證器檢查逐字引句與邏輯不變式。
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = OUT_PATH.with_suffix(".raw.json")
    tmp_path.write_text(json.dumps(triaged_pairs, ensure_ascii=False, indent=2), encoding="utf-8")

    # 透過型別化模組 CLI 執行確定性引句落地驗證，避免內嵌腳本脫離靜態檢查與測試。
    proc = subprocess.run(
        [
            "uv",
            "run",
            "python",
            "-m",
            "hospital_care_guide.pipelines.judgment_triage",
            str(tmp_path),
            str(OUT_PATH),
            str(MAX_PROMPT_CHARS),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    # 驗證失敗時保留原始暫存檔並立即拋錯中止，避免遺失分類結果或回報假成功。
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"確定性引句落地驗證失敗（已保留 {tmp_path}）：{detail}")
    if tmp_path.exists():
        tmp_path.unlink()
    log(f"確定性引句落地驗證：{proc.stdout.strip()}")
    print(json.dumps({"processed": len(triaged_pairs), "output": str(OUT_PATH), "tokens_used": tokens_used()}, ensure_ascii=False, indent=2))
