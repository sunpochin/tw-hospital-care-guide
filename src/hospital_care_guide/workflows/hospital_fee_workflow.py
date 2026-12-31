"""Track A Antigravity 多代理工作流：搜尋取件 → 多模態 OCR 萃取 → 獨立反幻覺驗證。

執行方式（透過 run_workflow 工具）：
  Args={"hospital_ids": ["ntuh", "vghtpe", "cgmh_linkou"], "max_tokens": 450000, "max_seconds": 480}
"""

import json
import os
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(WORKSPACES[0]) if WORKSPACES else Path.cwd()
TARGETS_PATH = ROOT / "src/hospital_care_guide/workflows/hospital_targets.json"
RAW_BASE = ROOT / "data/raw/hospital_fees"
OUT_BASE = ROOT / "data/processed/hospital_fees"

ALL_TARGETS = json.loads(TARGETS_PATH.read_text(encoding="utf-8"))
SELECTED_IDS = args.get("hospital_ids") or ["ntuh", "vghtpe", "cgmh_linkou"]
# 多輪工具呼叫會重複計入 cache_read_tokens，實測單院約 0.5M–1.5M tokens。
MAX_TOKENS = int(args.get("max_tokens") or 4_000_000)
MAX_SECONDS = int(args.get("max_seconds") or 600)
PRE_DISCOVERED = args.get("pre_discovered") or {}

TARGETS = [t for t in ALL_TARGETS if t["hospital_id"] in set(SELECTED_IDS)]
if not TARGETS:
    raise ValueError(f"找不到指定的醫院 ID: {SELECTED_IDS}")

DISCOVER_SCHEMA = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "source_url": {"type": ["string", "null"]},
        "artifact_path": {"type": ["string", "null"]},
        "artifact_sha256": {"type": ["string", "null"]},
        "artifact_type": {"type": ["string", "null"], "enum": ["pdf", "image", "html", None]},
        "note": {"type": "string"},
    },
    "required": ["found", "source_url", "artifact_path", "artifact_sha256", "artifact_type", "note"],
}

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "hospital_id": {"type": "string"},
        "hospital_name": {"type": "string"},
        "extracted_at": {"type": "string"},
        "extractor_model": {"type": "string"},
        "fee_12h_ntd": {"type": ["integer", "null"]},
        "fee_24h_ntd": {"type": ["integer", "null"]},
        "meal_fee_ntd": {"type": ["integer", "null"]},
        "meal_fee_policy": {"type": "string", "enum": ["included", "separate", "unknown"]},
        "cny_surcharge": {
            "type": "object",
            "properties": {
                "rule_type": {"type": "string", "enum": ["multiplier", "flat_add", "custom", "not_specified"]},
                "multiplier": {"type": ["number", "null"]},
                "flat_add_ntd": {"type": ["integer", "null"]},
                "days_description": {"type": ["string", "null"]},
                "raw_text": {"type": ["string", "null"]},
            },
            "required": ["rule_type", "multiplier", "flat_add_ntd", "days_description", "raw_text"],
        },
        "isolation_or_special_surcharge": {"type": ["string", "null"]},
        "effective_date": {"type": ["string", "null"]},
        "service_model": {"type": "string", "enum": ["one_on_one", "shared_integrated", "both", "unknown"]},
        "notes": {"type": ["string", "null"]},
        "evidence": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "source_url": {"type": "string"},
                    "artifact_path": {"type": ["string", "null"]},
                    "artifact_sha256": {"type": ["string", "null"]},
                    "artifact_type": {"type": "string", "enum": ["pdf", "image", "html"]},
                    "page_number": {"type": ["integer", "null"]},
                    "verbatim_quote": {"type": "string"},
                },
                "required": ["source_url", "artifact_path", "artifact_sha256", "artifact_type", "page_number", "verbatim_quote"],
            },
        },
    },
    "required": [
        "hospital_id", "hospital_name", "extracted_at", "extractor_model",
        "fee_12h_ntd", "fee_24h_ntd", "meal_fee_ntd", "meal_fee_policy",
        "cny_surcharge", "isolation_or_special_surcharge", "effective_date",
        "service_model", "notes", "evidence",
    ],
}

VERIFY_SCHEMA = {
    "type": "object",
    "properties": {
        "hospital_id": {"type": "string"},
        "verdict": {"type": "string", "enum": ["verified", "needs_correction", "unverifiable"]},
        "verifier_model": {"type": "string"},
        "verified_at": {"type": "string"},
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "field": {"type": "string"},
                    "extracted_value": {"type": ["string", "null"]},
                    "observed_value": {"type": ["string", "null"]},
                    "severity": {"type": "string", "enum": ["critical", "warning", "info"]},
                    "reason": {"type": "string"},
                },
                "required": ["field", "extracted_value", "observed_value", "severity", "reason"],
            },
        },
        "deterministic_warnings": {"type": "array", "items": {"type": "string"}},
        "corrected_fields": {"type": "object"},
        "summary": {"type": "string"},
    },
    "required": [
        "hospital_id", "verdict", "verifier_model", "verified_at",
        "issues", "deterministic_warnings", "corrected_fields", "summary",
    ],
}


def reconcile_and_save(hospital_id: str, bundle: dict) -> dict:
    OUT_BASE.mkdir(parents=True, exist_ok=True)
    out_path = OUT_BASE / f"{hospital_id}.json"
    fd, tmp_name = tempfile.mkstemp(dir=OUT_BASE, prefix=f".{hospital_id}.", suffix=".tmp.json")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(bundle, ensure_ascii=False, indent=2))

        # 透過型別化模組 CLI 於暫存檔整併驗證結論，避免內嵌腳本脫離靜態檢查與測試。
        proc = subprocess.run(
            [
                "uv",
                "run",
                "python",
                "-m",
                "hospital_care_guide.pipelines.fee_verifier",
                str(tmp_path),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            log(f"[{hospital_id}] deterministic reconcile failed: {detail}")
            raise RuntimeError(f"[{hospital_id}] 確定性驗證整併失敗：{detail}")
        reconciled = json.loads(tmp_path.read_text(encoding="utf-8"))
        os.replace(tmp_path, out_path)
        return reconciled
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def save_failure_or_preserve_verified(
    hospital_id: str,
    bundle: dict,
    reason: str,
    failed_at: str,
) -> dict:
    """兩條失敗路徑共用同一個持久化 helper，避免行為分歧遺失既有 verified 結果。"""
    from hospital_care_guide.pipelines.fee_verifier import (
        persist_hospital_failure_bundle,
    )

    return persist_hospital_failure_bundle(
        OUT_BASE,
        hospital_id,
        bundle,
        reason=reason,
        failed_at=failed_at,
        reconcile_fn=reconcile_and_save,
    )


async def process_hospital(target: dict) -> dict:
    hid = target["hospital_id"]
    name = target["name"]
    domain = target["official_domain"]
    raw_dir = RAW_BASE / hid
    raw_dir.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat()

    try:
        # Stage 1: 若外部已提供下載好且驗證雜湊的原檔，直接重用避免重複抓取。
        if hid in PRE_DISCOVERED:
            disc = PRE_DISCOVERED[hid]
            discover_tokens = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "total_tokens": 0}
            log(f"[{hid}] discover reused pre_discovered url={disc['source_url']}")
        else:
            # 搜尋官網並下載原始檔 + SHA-256（嚴禁繞過 CAPTCHA/Cloudflare/登入牆）
            discover_prompt = f"""你是台灣醫療公開資料搜尋專員。任務：找出「{name}」（官方網域：{domain}）公開的**住院看護／照顧服務員／病患服務員／住院整合照護自費收費標準**公告（PDF、圖片或 HTML 網頁皆可）。

規則：
1. 只使用 `search_web` 與 `run_command`（`curl -sSL` 或 Python urllib）存取公開官方網頁或 PDF。若遇到 CAPTCHA、Cloudflare 驗證頁或登入牆，**絕對不可嘗試繞過**，直接回報 `found=false` 並誠實說明原因。
2. 優先尋找含明確價格（12小時／24小時、自負額、春節加價）的 `{domain}` 官方網址。
3. 若找到可用檔案：
   - 存到 `{raw_dir}/` 目錄（例如 `fee_notice.pdf`、`fee_notice.jpg` 或 `fee_page.html`）。
   - 用 `shasum -a 256` 計算檔案的完整 SHA-256 雜湊。
   - 若存到的是 HTML，確認檔案真的包含看護／照服員／收費文字（而非空殼 JS 頁或 403/驗證頁）。若只有 JS 空殼或無法取得原文，請回報 `found=false` 並說明原因。
4. 不可捏造網址、金額或雜湊。關鍵字參考：{", ".join(target["search_keywords"])}。備註：{target.get("notes") or "無"}。

完成後呼叫 `finish` 回傳 JSON。"""
            discover_agent = agent(discover_prompt, schema=DISCOVER_SCHEMA, role=f"Discover {hid}", model="flash")
            disc = await discover_agent
            discover_tokens = tokens_used(discover_agent)
            log(f"[{hid}] discover found={disc['found']} url={disc['source_url']}")

        if not disc["found"] or (not disc.get("artifact_path") and not disc.get("artifacts")):
            bundle = {
                "extraction": {
                    "hospital_id": hid,
                    "hospital_name": name,
                    "extracted_at": now_iso,
                    "extractor_model": "flash",
                    "fee_12h_ntd": None,
                    "fee_24h_ntd": None,
                    "meal_fee_ntd": None,
                    "meal_fee_policy": "unknown",
                    "cny_surcharge": {
                        "rule_type": "not_specified",
                        "multiplier": None,
                        "flat_add_ntd": None,
                        "days_description": None,
                        "raw_text": None,
                    },
                    "isolation_or_special_surcharge": None,
                    "effective_date": None,
                    "service_model": "unknown",
                    "notes": f"未能取得可驗證原始檔：{disc['note']}",
                    "evidence": [],
                },
                "verification": {
                    "hospital_id": hid,
                    "verdict": "unverifiable",
                    "verifier_model": "none",
                    "verified_at": now_iso,
                    "issues": [],
                    "deterministic_warnings": [],
                    "corrected_fields": {},
                    "summary": disc["note"],
                },
                "tokens": discover_tokens,
            }
            return save_failure_or_preserve_verified(hid, bundle, disc["note"], now_iso)

        # 支援單檔與多檔交叉佐證清單（例如臺大同時附上整合照護傳單與官方自費價目表）。
        artifacts = disc.get("artifacts") or [
            {
                "artifact_path": disc["artifact_path"],
                "artifact_type": disc["artifact_type"],
                "source_url": disc["source_url"],
                "artifact_sha256": disc["artifact_sha256"],
            }
        ]
        artifacts_block = "\n".join(
            f"- 檔案 {idx + 1}：`{a['artifact_path']}`（類型：`{a['artifact_type']}`，來源：`{a['source_url']}`，SHA-256：`{a['artifact_sha256']}`"
            + (f"，提示：{a['hint']}" if a.get("hint") else "")
            + "）"
            for idx, a in enumerate(artifacts)
        )

        # Stage 2: 多模態 OCR / 網頁內文結構化萃取
        extract_prompt = f"""你是台灣醫療費用資料萃取專員。請用 `read_file` 讀取下列所有已下載的官方原始檔案（若為 PDF 或圖片，請用多模態視覺閱讀表格與備註小字，可依提示頁碼直接鎖定）：
{artifacts_block}
- 醫院：`{name}`（`hospital_id="{hid}"`）
- `extracted_at`: `"{now_iso}"`
- `extractor_model`: `"flash"`

嚴格規則：
1. 若原檔是 1對1 看護收費，抽出 `fee_12h_ntd` 與 `fee_24h_ntd`；若原檔**只有**衛福部「住院整合照護」共照方案，將 `service_model` 設為 `"shared_integrated"` 並把每日金額寫入 `notes`（不要錯填為 24h 一對一價）。
2. 若未提及某欄位，一律填 `null` / `"unknown"` / `"not_specified"`，嚴禁推測。
3. 至少附上 1 筆 `evidence`（若交叉引用多份檔案，每份引用到的檔案都附一筆），其 `verbatim_quote` 必須是原檔看得到的逐字內容，並填正確 `source_url`、`artifact_path`、`artifact_sha256`、`artifact_type`。

完成後呼叫 `finish` 回傳符合 schema 的 JSON。"""
        extract_agent = agent(extract_prompt, schema=EXTRACT_SCHEMA, role=f"Extract {hid}", model="flash")
        extraction = await extract_agent
        log(f"[{hid}] extract 12h={extraction['fee_12h_ntd']} 24h={extraction['fee_24h_ntd']} model={extraction['service_model']}")

        # Stage 3: 獨立零歷史上下文驗證 Agent（只看原檔與 Stage 2 JSON）
        verify_prompt = f"""你是獨立的反幻覺稽核員（沒有參與前面的搜尋與萃取）。請只根據以下官方原始檔案與萃取 JSON，逐欄位核對每個數字、伙食費政策、春節加價規則、生效日期與服務模式，找出任何幻覺、抄反、單位錯誤或遺漏例外條款：

{artifacts_block}
請用 `read_file` 親自閱讀上述引用原檔。
- 醫院：`{name}`（`hospital_id="{hid}"`）
- `verifier_model`: `"inherit"`
- `verified_at`: `"{datetime.now(timezone.utc).isoformat()}"`
- 待核對萃取結果 JSON：
```json
{json.dumps(extraction, ensure_ascii=False, indent=2)}
```

判定準則：
- `verified`：所有重要數字與規則皆能在原檔找到明確依據，無嚴重錯誤。
- `needs_correction`：發現至少一項 `critical` 問題（如 12h/24h 抄反、金額錯誤、春節倍率幻覺、把整合共照價誤填成一對一價、引句捏造），並在 `corrected_fields` 列出正確值。
- `unverifiable`：原檔模糊不清、內容不相關、或被攔截無法判斷價格。

完成後呼叫 `finish` 回傳 JSON。"""
        verify_agent = agent(verify_prompt, schema=VERIFY_SCHEMA, role=f"Verify {hid}", model="inherit")
        verification = await verify_agent
        log(f"[{hid}] verify verdict={verification['verdict']} issues={len(verification['issues'])}")

        bundle = {
            "extraction": extraction,
            "verification": verification,
            "tokens": {
                "discover": discover_tokens,
                "extract": tokens_used(extract_agent),
                "verify": tokens_used(verify_agent),
            },
        }
        return reconcile_and_save(hid, bundle)

    except BudgetExceeded:
        # 預算超過時必須往上拋，不可被一般例外吞掉。
        raise
    except Exception as exc:
        log(f"[{hid}] failed: {exc}")
        bundle = {
            "extraction": {
                "hospital_id": hid,
                "hospital_name": name,
                "extracted_at": now_iso,
                "extractor_model": "error",
                "fee_12h_ntd": None,
                "fee_24h_ntd": None,
                "meal_fee_ntd": None,
                "meal_fee_policy": "unknown",
                "cny_surcharge": {
                    "rule_type": "not_specified",
                    "multiplier": None,
                    "flat_add_ntd": None,
                    "days_description": None,
                    "raw_text": None,
                },
                "isolation_or_special_surcharge": None,
                "effective_date": None,
                "service_model": "unknown",
                "notes": f"工作流執行失敗：{exc}",
                "evidence": [],
            },
            "verification": {
                "hospital_id": hid,
                "verdict": "unverifiable",
                "verifier_model": "none",
                "verified_at": now_iso,
                "issues": [],
                "deterministic_warnings": [],
                "corrected_fields": {},
                "summary": f"工作流執行例外：{exc}",
            },
        }
        return save_failure_or_preserve_verified(hid, bundle, str(exc), now_iso)


phase("Track A Hospital Fee Discovery, Extraction & Verification")
results = await with_budget(
    lambda: parallel(TARGETS, process_hospital),
    max_tokens=MAX_TOKENS,
    max_agents=len(TARGETS) * 3,
    max_seconds=MAX_SECONDS,
)

total_tok = tokens_used()
log(f"完成 {len(results)} 家醫院；總 Token：{total_tok['total_tokens']:,}")
print(
    json.dumps(
        {
            "hospitals": [
                {
                    "hospital_id": r["extraction"]["hospital_id"],
                    "hospital_name": r["extraction"]["hospital_name"],
                    "fee_12h_ntd": r["extraction"]["fee_12h_ntd"],
                    "fee_24h_ntd": r["extraction"]["fee_24h_ntd"],
                    "service_model": r["extraction"]["service_model"],
                    "verdict": r["verification"]["verdict"],
                    "warnings": r["verification"]["deterministic_warnings"],
                }
                for r in results
            ],
            "tokens_used": total_tok,
        },
        ensure_ascii=False,
        indent=2,
    )
)
