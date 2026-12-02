# -*- coding: utf-8 -*-
"""
GovProAI V2.0 - Google ADK FunctionTools 工具集（KM 素材攝取、277項錯誤態樣比對、防弊覆核與原子持久化）
本模組之函式皆遵循 Google ADK FunctionTool 規格（明確型別標註、JSON 可序列化回傳值、清楚 docstring）：
  - 本地／內網模式：直接透過 FileLock + os.replace 原子寫入 data/km_materials.json。
  - 雲端 Agent Runtime 模式：可透過環境變數 `KM_LOCAL_WEBHOOK_URL` 或參數 `webhook_url`
    將結構化驗證結果回傳至內網 FastAPI 主機統一落盤，避免依賴雲端容器之 ephemeral 磁碟。
"""

from typing import Dict, Any, List, Optional
import json
import os

from backend.document_parser import extract_official_doc_metadata
from backend.erroneous_patterns_skill import (
    run_erroneous_patterns_skill_audit,
    ERRONEOUS_PATTERNS_BY_CODE,
)
from backend.dispute_km_engine import KM_REPO
from backend.km_schemas import (
    ParsedCaseDraft,
    PatternMatchReport,
    MatchedPatternRecord,
    GovernanceReviewReport,
)
from backend.km_storage import DOC_TYPE_CATEGORY_MAP


def parse_case_material_tool(
    raw_text: str,
    doc_type_hint: str = "auto",
    filename: str = "",
) -> Dict[str, Any]:
    """
    [ADK Tool - CaseParserAgent]
    解析異議處理、申訴審議判斷、履約爭議調解、工程會函釋、採購稽核／施工查核報告
    或監察／廉政調查報告之原始文本，抽取案號、機關、金額、日期、法條與爭點，
    並回傳符合 Pydantic ParsedCaseDraft 規範之結構化草稿 JSON。
    """
    meta = extract_official_doc_metadata(
        text=raw_text or "",
        filename=filename or "",
        doc_type_hint=doc_type_hint or "auto",
    )
    doc_type = meta["doc_type"]
    budget_twd = float(meta.get("budget_twd") or 0.0)

    missing_fields: List[str] = []
    if not meta.get("case_no") or meta["case_no"].startswith("DOC-"):
        missing_fields.append("case_no（發文字號／案號尚未明確辨識）")
    if budget_twd <= 0:
        missing_fields.append("budget_twd（標案金額未於文本中偵測到，建議人工補填）")
    if not meta.get("agency") or "待確認" in meta.get("agency", ""):
        missing_fields.append("agency（受查核／招標機關名稱建議人工確認）")
    if not meta.get("law_refs"):
        missing_fields.append("law_refs（未檢出明確採購法條號，將由錯誤態樣比對代理補齊）")

    draft = ParsedCaseDraft(
        doc_type=doc_type,
        category=DOC_TYPE_CATEGORY_MAP.get(doc_type, "稽核／查核報告"),
        case_no=meta.get("case_no", ""),
        title=meta.get("title", ""),
        authority=meta.get("authority", ""),
        agency=meta.get("agency", ""),
        procurement_category=meta.get("procurement_category", "engineering"),
        budget_twd=budget_twd,
        budget_wan=round(budget_twd / 10_000.0, 2),
        case_date=meta.get("case_date", ""),
        outcome=meta.get("outcome", ""),
        dispute_topic=meta.get("dispute_topic", ""),
        facts_summary=meta.get("facts_summary", ""),
        decision_or_findings=meta.get("decision_or_findings", ""),
        law_refs=list(meta.get("law_refs") or []),
        tags=list(meta.get("tags") or []),
        missing_fields=missing_fields,
    )
    return draft.model_dump(mode="json")


def match_erroneous_patterns_tool(
    case_text: str,
    case_title: str = "KM 知識管理素材錯誤行為態樣檢核",
    checked_codes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    [ADK Tool - ErroneousPatternMatcherAgent]
    載入並串接「政府採購錯誤行為態樣 Agent Skill（五大模組共 277 項準則）」
    與機關 data/km_materials.json 即時高頻缺失頻次，對案件爭點進行語意與條款比對，
    輸出含信心分數（confidence）、溯源理由（rationale）與高頻熱點預警之 PatternMatchReport。
    """
    hotspot_freq = KM_REPO.get_hotspot_frequencies()
    audit = run_erroneous_patterns_skill_audit(
        text=case_text or "",
        checked_codes=checked_codes or [],
        case_title=case_title or "KM 知識管理素材檢核",
        hotspot_freq_map=hotspot_freq,
    )

    matched_records: List[MatchedPatternRecord] = []
    top_missing_tags: List[str] = []
    for mp in audit["matched_patterns"]:
        matched_records.append(
            MatchedPatternRecord(
                code=mp["code"],
                name=f"{mp['category']} {mp['item_no']}".strip(),
                category=mp["category"],
                item_no=mp["item_no"],
                severity=mp["severity"],
                legal_basis=mp["legal_basis"],
                confidence=float(mp.get("confidence", 0.86)),
                rationale=mp.get("rationale", ""),
                is_agency_hotspot=bool(mp.get("is_agency_hotspot", False)),
            )
        )
        short_tag = mp["category"].split("｜")[0].lstrip("一二三四五六七八九十、").strip()
        if short_tag and short_tag not in top_missing_tags:
            top_missing_tags.append(short_tag)

    report = PatternMatchReport(
        skill_source="procurement_erroneous_patterns_277",
        risk_score=int(audit["risk_score"]),
        risk_level=audit["risk_level"],
        matched_patterns=matched_records,
        matched_pattern_codes=list(audit["matched_codes"]),
        top_missing_tags=top_missing_tags[:6],
        hotspot_alerts=list(audit.get("hotspot_alerts") or []),
    )
    return report.model_dump(mode="json")


def review_governance_summary_tool(
    draft_json: str,
    matched_patterns_json: str,
) -> Dict[str, Any]:
    """
    [ADK Tool - GovernanceReviewerAgent]
    檢核解析草稿是否遺漏標案金額、法條或缺失歸因，產出精簡之「防弊重點摘要（executive_summary）」、
    「知識管理教訓（km_lessons）」與「後續採購／查核提醒清單（governance_reminders）」，
    供人機協作（HITL）審核確認後再行寫入正式知識庫。
    """
    draft = json.loads(draft_json) if isinstance(draft_json, str) else dict(draft_json or {})
    pattern_rep = (
        json.loads(matched_patterns_json)
        if isinstance(matched_patterns_json, str)
        else dict(matched_patterns_json or {})
    )

    warnings: List[str] = list(draft.get("missing_fields") or [])
    matched_list = pattern_rep.get("matched_patterns") or []
    if not matched_list:
        warnings.append("matched_patterns（尚未自動命中特定錯誤行為態樣，建議稽核人員由 277 項清單手動勾選關聯態樣）")

    # 計算資料完備度分數
    score = 100
    score -= min(40, len(warnings) * 10)
    if not (draft.get("decision_or_findings") or "").strip():
        warnings.append("decision_or_findings（欠缺審議判斷／查核調查結論）")
        score -= 15
    score = max(25, score)

    # 產出精簡防弊重點摘要
    cat_label = draft.get("category") or "採購查核／爭議案件"
    budget_wan = float(draft.get("budget_wan") or 0.0)
    budget_phrase = f"（預算約 {budget_wan:,.1f} 萬元）" if budget_wan > 0 else ""
    code_list = [m.get("code", "") for m in matched_list[:4] if isinstance(m, dict)]
    codes_phrase = f"，命中錯誤態樣 {'、'.join(code_list)}" if code_list else ""
    exec_summary = (
        f"【{cat_label}】{draft.get('title', '採購案件')}{budget_phrase}；"
        f"核心爭點為「{draft.get('dispute_topic', '採購法規遵循')}」{codes_phrase}，"
        f"處置結果：{draft.get('outcome', '已納管追蹤')}。"
    )

    # 彙整 KM 防弊教訓與後續採購／查核提醒
    lessons_lines: List[str] = []
    reminders: List[str] = []
    for idx, mp in enumerate(matched_list[:6], start=1):
        code = mp.get("code", "")
        meta = ERRONEOUS_PATTERNS_BY_CODE.get(code)
        remediation = meta["remediation"] if meta else mp.get("rationale", "")
        lessons_lines.append(f"{idx}. [{code}] {remediation}")
        if mp.get("is_agency_hotspot"):
            reminders.append(f"🔥【重複熱點防堵】針對 [{code}]（{mp.get('category', '')}），請列入機關下一年度採購稽核必檢項目。")
        else:
            reminders.append(f"🛡️【招標／履約把關】請依 {mp.get('legal_basis', '政府採購法')} 預先檢核 [{code}] 避免重蹈覆轍。")

    if not lessons_lines:
        lessons_lines.append("1. 建議保留本案公文與會議紀錄作為機關內部教育訓練及採購稽核參考案例。")
        reminders.append("📋 辦理公告金額（150萬元）以上採購前，請確認已依 115 年新制完成公開閱覽、資格規格及第 70-1 條職安衛檢核。")

    review = GovernanceReviewReport(
        quality_score=score,
        completeness_warnings=warnings,
        executive_summary=exec_summary,
        km_lessons="\n".join(lessons_lines),
        governance_reminders=reminders[:5],
        hitl_recommended=True,
        ready_to_commit=bool((draft.get("title") or "").strip()),
    )
    return review.model_dump(mode="json")


def save_km_material_tool(
    item_payload: Dict[str, Any],
    allow_duplicate: bool = False,
    webhook_url: str = "",
    webhook_token: str = "",
    prefer_local: bool = False,
) -> Dict[str, Any]:
    """
    [ADK FunctionTool - 本地原子化持久化工具]
    將通過 Pydantic Schema 驗證與 HITL 確認之 KM 素材安全寫入 data/km_materials.json：
      - 執行去重指紋檢核（依案號＋來源類別＋爭點雜湊）
      - 補齊系統欄位（id、created_at、is_user_added、audit_hash_sha256）
      - 透過 FileLock ＋ 暫存檔 fsync ＋ os.replace 原子替換，避免並發損毀 JSON
      - 若處於雲端 Agent Runtime（設定環境變數 KM_LOCAL_WEBHOOK_URL 或傳入 webhook_url，且 prefer_local=False），
        改透過 HTTP POST Webhook（夾帶 X-KM-Webhook-Token 驗證標頭）回傳至內網 FastAPI 主機統一落盤，
        避免 ephemeral 容器資料遺失。
    """
    target_webhook = "" if prefer_local else (webhook_url or os.getenv("KM_LOCAL_WEBHOOK_URL", "")).strip()
    if target_webhook:
        import httpx

        token = (webhook_token or os.getenv("KM_WEBHOOK_API_TOKEN", "")).strip()
        timeout_sec = float(os.getenv("KM_WEBHOOK_TIMEOUT_SEC", "15.0"))
        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if token:
            headers["X-KM-Webhook-Token"] = token

        resp = httpx.post(
            target_webhook,
            json={**item_payload, "allow_duplicate": allow_duplicate},
            headers=headers,
            timeout=timeout_sec,
        )
        resp.raise_for_status()
        return {
            "persistence_mode": "remote_webhook",
            "webhook_url": target_webhook,
            "token_sent": bool(token),
            "response": resp.json(),
        }

    res = KM_REPO.create_material(item_payload, allow_duplicate=allow_duplicate)
    return {
        "persistence_mode": "local_atomic_json",
        "storage_path": str(KM_REPO.data_file),
        "duplicate_detected": res["duplicate_detected"],
        "existing_id": res["existing_id"],
        "record": res["record"],
        "metadata": res["metadata"],
    }


def get_km_hotspots_tool(top_n: int = 8) -> Dict[str, Any]:
    """
    [ADK FunctionTool - 防弊回饋閉環熱點查詢工具]
    讀取 data/km_materials.json 即時統計機關最高頻命中的政府採購錯誤行為態樣 TOP 排行，
    供風險掃描代理與稽核人員掌握機關最新防弊熱點。
    """
    analytics = KM_REPO.get_analytics()
    return {
        "schema_version": analytics.get("schema_version", "2.0.0"),
        "updated_at": analytics.get("updated_at", ""),
        "total_materials": analytics.get("total_materials", 0),
        "user_contributed_count": analytics.get("user_contributed_count", 0),
        "total_budget_wan": analytics.get("total_budget_wan", 0.0),
        "top_hotspots": (analytics.get("top_erroneous_patterns") or [])[: max(1, int(top_n))],
    }

