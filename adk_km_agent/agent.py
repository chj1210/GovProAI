# -*- coding: utf-8 -*-
"""
GovProAI V2.0 - Google ADK 多代理協同管線（km_ingestion_pipeline & root_agent）
架構設計：
  root_agent (KM 知識管理總協調代理)
   └── km_ingestion_pipeline (SequentialAgent)
        ├── 1. CaseParserAgent            (素材解析與 Pydantic 草稿結構化)
        ├── 2. ErroneousPatternMatcherAgent (串接 277 項「政府採購錯誤行為態樣 Agent Skill」＋機關熱點回饋)
        └── 3. GovernanceReviewerAgent    (完備性覆核、防弊摘要、HITL 確認 ➔ save_km_material_tool 原子落盤)

部署雙模式支援：
  - 【ADK Runtime / Cloud / `adk web` 模式】：安裝 `google-adk` 後自動建立標準 `LlmAgent` / `SequentialAgent` / `FunctionTool`，
    並可設定環境變數 `KM_LOCAL_WEBHOOK_URL` 將結構化結果回寫內網 FastAPI 主機（避免雲端容器 ephemeral 磁碟遺失）。
  - 【內網離線 FastAPI 模式】：零外部網路與 LLM Key 依賴，透過 `run_km_ingestion_pipeline(...)` 執行完全相同之四階段結構化管線，
    並透過 `FileLock + fsync + os.replace` 安全落盤於 `data/km_materials.json`。
"""

from typing import Dict, Any, List, Optional
import json
import os
import time

from backend.erroneous_patterns_skill import load_skill_markdown
from backend.dispute_km_engine import KM_REPO
from backend.km_schemas import (
    ParsedCaseDraft,
    PatternMatchReport,
    GovernanceReviewReport,
    AdkPipelineTraceStep,
    KmPipelineResult,
)
from backend.km_storage import normalize_raw_item
from adk_km_agent.tools import (
    parse_case_material_tool,
    match_erroneous_patterns_tool,
    review_governance_summary_tool,
    save_km_material_tool,
    get_km_hotspots_tool,
)

ADK_MODEL = os.getenv("GOVPRO_ADK_MODEL", "gemini-2.5-flash")

# 載入標準 Agent Skill 檢核準則供 ADK Agent Instruction 注入
ERRONEOUS_SKILL_PROMPT_SNIPPET = load_skill_markdown()[:3500]

CASE_PARSER_INSTRUCTION = """
你是政府採購 AI 領航員平台（GovProAI）的「素材解析與結構化代理 (CaseParserAgent)」。
任務：
1. 接收機關輸入之原始文本或公文／報告內容（涵蓋：工程會函釋、異議處理、申訴審議判斷、履約爭議調解、採購稽核／施工查核報告、監察／廉政調查報告）。
2. 必須呼叫 `parse_case_material_tool` 抽取案號、機關別、標案金額、爭議／缺失爭點、法條依據、處置結論與日期。
3. 確認輸出嚴格符合 ParsedCaseDraft Pydantic Schema，並將結果存入 state['parsed_draft'] 交棒給下一位代理。
"""

PATTERN_MATCHER_INSTRUCTION = f"""
你是 GovProAI 的「錯誤行為態樣比對代理 (ErroneousPatternMatcherAgent)」。
你必須依據下列「政府採購錯誤行為態樣 Agent Skill（五大模組 277 項準則）」執行雙重比對，
並呼叫 `match_erroneous_patterns_tool` 與 `get_km_hotspots_tool` 取得信心分數、溯源理由與本機關高頻缺失熱點預警：

{ERRONEOUS_SKILL_PROMPT_SNIPPET}

完成比對後，將完整 PatternMatchReport 存入 state['pattern_report']。
"""

GOVERNANCE_REVIEWER_INSTRUCTION = """
你是 GovProAI 的「品質覆核與防弊摘要代理 (GovernanceReviewerAgent)」。
任務：
1. 讀取 state['parsed_draft'] 與 state['pattern_report']，呼叫 `review_governance_summary_tool` 檢查是否遺漏標案金額、法條或缺失歸因。
2. 產出精簡「防弊重點摘要」、「知識管理教訓」與「後續採購／查核提醒清單」。
3. 遵循人機協作（HITL）原則：若使用者已明確確認寫入，始呼叫 `save_km_material_tool` 執行去重檢核、計算 SHA-256 稽核軌跡並原子化持久化至 data/km_materials.json（或透過 KM_LOCAL_WEBHOOK_URL 回寫內網主機）。
"""

ROOT_COORDINATOR_INSTRUCTION = """
你是「政府採購 AI 領航員平台 V2.0 (GovProAI)」階段三 KM 知識管理總協調代理（root_agent）。
當機關人員提供異議、申訴、調解、工程會函釋或稽核／監察調查報告時，請委派 `km_ingestion_pipeline` 依序完成：
1. CaseParserAgent（結構化解析）
2. ErroneousPatternMatcherAgent（277項錯誤行為態樣比對與熱點預警）
3. GovernanceReviewerAgent（品質覆核、防弊摘要與 HITL 確認後呼叫 save_km_material_tool 寫入）
若使用者僅查詢機關目前高頻缺失熱點，請直接呼叫 `get_km_hotspots_tool` 回覆。
"""


# ============================================================================
# 嘗試載入正式 Google ADK SDK（若環境已安裝 `google-adk`）
# ============================================================================

ADK_SDK_INSTALLED = False
case_parser_agent: Any = None
pattern_matcher_agent: Any = None
governance_reviewer_agent: Any = None
km_ingestion_pipeline: Any = None
root_agent: Any = None

try:
    from google.adk.agents import LlmAgent, SequentialAgent  # type: ignore
    from google.adk.tools import FunctionTool  # type: ignore

    ADK_SDK_INSTALLED = True

    case_parser_agent = LlmAgent(
        name="CaseParserAgent",
        model=ADK_MODEL,
        description="解析五類政府採購爭議與查核／調查報告原始文本，輸出符合 Pydantic 規範的結構化草稿 JSON。",
        instruction=CASE_PARSER_INSTRUCTION,
        tools=[FunctionTool(parse_case_material_tool)],
        output_key="parsed_draft",
    )

    pattern_matcher_agent = LlmAgent(
        name="ErroneousPatternMatcherAgent",
        model=ADK_MODEL,
        description="串接政府採購錯誤行為態樣 Agent Skill（277 項準則）與機關 KM 熱點，產出信心分數與溯源理由。",
        instruction=PATTERN_MATCHER_INSTRUCTION,
        tools=[
            FunctionTool(match_erroneous_patterns_tool),
            FunctionTool(get_km_hotspots_tool),
        ],
        output_key="pattern_report",
    )

    governance_reviewer_agent = LlmAgent(
        name="GovernanceReviewerAgent",
        model=ADK_MODEL,
        description="覆核草稿完整性、產出防弊摘要與後續提醒，並於 HITL 確認後呼叫 save_km_material_tool 原子寫入。",
        instruction=GOVERNANCE_REVIEWER_INSTRUCTION,
        tools=[
            FunctionTool(review_governance_summary_tool),
            FunctionTool(save_km_material_tool),
        ],
        output_key="governance_review",
    )

    km_ingestion_pipeline = SequentialAgent(
        name="km_ingestion_pipeline",
        description="KM 素材攝取、277 項錯誤行為態樣標註、防弊覆核與本地原子持久化協同管線。",
        sub_agents=[
            case_parser_agent,
            pattern_matcher_agent,
            governance_reviewer_agent,
        ],
    )

    root_agent = LlmAgent(
        name="govpro_km_root_agent",
        model=ADK_MODEL,
        description="GovProAI 階段三知識管理與防弊標註總協調代理（ADK Root Agent）。",
        instruction=ROOT_COORDINATOR_INSTRUCTION,
        sub_agents=[km_ingestion_pipeline],
        tools=[FunctionTool(get_km_hotspots_tool)],
    )
except ImportError:
    ADK_SDK_INSTALLED = False

    # 零外部依賴環境下提供標準結構描述符，方便 FastAPI 與藍圖 API 檢視
    km_ingestion_pipeline = {
        "name": "km_ingestion_pipeline",
        "type": "SequentialAgent (Local Deterministic Compatible)",
        "sub_agents": [
            "CaseParserAgent",
            "ErroneousPatternMatcherAgent",
            "GovernanceReviewerAgent",
        ],
    }
    root_agent = {
        "name": "govpro_km_root_agent",
        "type": "LlmAgent Coordinator (Local ADK Compatible Mode)",
        "model": ADK_MODEL,
        "pipeline": km_ingestion_pipeline,
    }


# ============================================================================
# 內網離線／FastAPI 即時協同執行器（與 ADK 管線完全對齊之四階段工作流）
# ============================================================================

def get_adk_pipeline_blueprint() -> Dict[str, Any]:
    """回傳 ADK 多代理架構狀態、子代理清單、工具鏈與目前機關防弊閉環熱點。"""
    hotspots = get_km_hotspots_tool(top_n=8)
    return {
        "pipeline_name": "km_ingestion_pipeline",
        "root_agent_name": "govpro_km_root_agent",
        "adk_sdk_installed": ADK_SDK_INSTALLED,
        "runtime_mode": "google_adk_sdk" if ADK_SDK_INSTALLED else "local_adk_compatible",
        "configured_model": ADK_MODEL,
        "webhook_configured": bool(os.getenv("KM_LOCAL_WEBHOOK_URL", "").strip()),
        "storage_schema_version": hotspots.get("schema_version", "2.0.0"),
        "storage_file": str(KM_REPO.data_file),
        "skill_source": "procurement_erroneous_patterns_277",
        "agents": [
            {
                "step": 1,
                "name": "CaseParserAgent",
                "title": "素材解析與結構化代理",
                "tool": "parse_case_material_tool",
                "output_schema": "ParsedCaseDraft",
                "responsibility": "接收異議、申訴、調解、函釋與稽核／監察調查報告原文，抽取案號、機關、金額、法條與爭點。",
            },
            {
                "step": 2,
                "name": "ErroneousPatternMatcherAgent",
                "title": "錯誤行為態樣比對代理",
                "tool": "match_erroneous_patterns_tool",
                "output_schema": "PatternMatchReport",
                "responsibility": "串接 277 項「政府採購錯誤行為態樣 Agent Skill」與機關熱點頻次，輸出信心分數、溯源理由與高頻標籤。",
            },
            {
                "step": 3,
                "name": "GovernanceReviewerAgent",
                "title": "品質覆核／防弊摘要代理",
                "tool": "review_governance_summary_tool",
                "output_schema": "GovernanceReviewReport",
                "responsibility": "檢核缺漏欄位、產出防弊重點摘要與後續採購／查核提醒，支援 HITL 確認。",
            },
            {
                "step": 4,
                "name": "save_km_material_tool",
                "title": "原子化本地持久化工具 (FunctionTool)",
                "tool": "save_km_material_tool",
                "output_schema": "KmRepositoryDocument",
                "responsibility": "執行去重指紋檢核、計算 SHA-256 軌跡雜湊，以 FileLock ＋ os.replace 安全寫入 data/km_materials.json（或 Webhook 回寫內網）。",
            },
        ],
        "live_hotspots": hotspots,
    }


def run_km_ingestion_pipeline(
    raw_text: str,
    doc_type_hint: str = "auto",
    filename: str = "",
    hitl_confirm: bool = False,
    allow_duplicate: bool = False,
    checked_codes: Optional[List[str]] = None,
    override_fields: Optional[Dict[str, Any]] = None,
    prefer_local: bool = True,
) -> KmPipelineResult:
    """
    執行完整 ADK 四階段協同管線：
      Stage 1: CaseParserAgent -> ParsedCaseDraft
      Stage 2: ErroneousPatternMatcherAgent -> PatternMatchReport (277 項 Skill + 機關熱點回饋)
      Stage 3: GovernanceReviewerAgent -> GovernanceReviewReport (品質覆核 + 防弊摘要)
      Stage 4: (當 hitl_confirm=True) save_km_material_tool -> 去重檢核 + FileLock + os.replace 原子落盤
    """
    trace: List[AdkPipelineTraceStep] = []

    # --- Step 1: CaseParserAgent ---
    t0 = time.perf_counter()
    draft_dict = parse_case_material_tool(
        raw_text=raw_text,
        doc_type_hint=doc_type_hint,
        filename=filename,
    )
    # 允許 HITL 使用者微調覆寫特定欄位（例如補填案號、機關、預算金額）
    if override_fields:
        for k, v in override_fields.items():
            if v is not None and v != "":
                draft_dict[k] = v
        if "budget_twd" in override_fields and override_fields["budget_twd"] is not None:
            b_twd = float(override_fields["budget_twd"] or 0.0)
            draft_dict["budget_twd"] = b_twd
            draft_dict["budget_wan"] = round(b_twd / 10_000.0, 2)

    parsed_draft = ParsedCaseDraft.model_validate(draft_dict)
    trace.append(
        AdkPipelineTraceStep(
            agent_name="CaseParserAgent",
            role="素材解析與結構化代理",
            status="COMPLETED",
            latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            output_summary=(
                f"分類={parsed_draft.category}｜案號={parsed_draft.case_no}｜"
                f"預算={parsed_draft.budget_wan:,.1f}萬｜法條={len(parsed_draft.law_refs)}項"
            ),
        )
    )

    # --- Step 2: ErroneousPatternMatcherAgent ---
    t1 = time.perf_counter()
    match_text = "\n".join([
        parsed_draft.title,
        parsed_draft.dispute_topic,
        raw_text or "",
        parsed_draft.facts_summary,
        parsed_draft.decision_or_findings,
    ])
    pattern_dict = match_erroneous_patterns_tool(
        case_text=match_text,
        case_title=parsed_draft.title,
        checked_codes=checked_codes or [],
    )
    pattern_report = PatternMatchReport.model_validate(pattern_dict)
    codes_preview = "、".join(pattern_report.matched_pattern_codes[:4]) or "無直接命中"
    trace.append(
        AdkPipelineTraceStep(
            agent_name="ErroneousPatternMatcherAgent",
            role="277項錯誤行為態樣比對代理",
            status="COMPLETED",
            latency_ms=round((time.perf_counter() - t1) * 1000, 2),
            output_summary=(
                f"風險={pattern_report.risk_level}({pattern_report.risk_score}分)｜"
                f"命中 {len(pattern_report.matched_patterns)} 項（{codes_preview}）｜"
                f"熱點預警 {len(pattern_report.hotspot_alerts)} 則"
            ),
        )
    )

    # 若原文本未明確抽出法條，自動從命中的錯誤態樣補齊法條依據
    enriched_laws = list(parsed_draft.law_refs)
    if not enriched_laws:
        for mp in pattern_report.matched_patterns[:5]:
            if mp.legal_basis and mp.legal_basis not in enriched_laws:
                enriched_laws.append(mp.legal_basis)
        parsed_draft.law_refs = enriched_laws

    # --- Step 3: GovernanceReviewerAgent ---
    t2 = time.perf_counter()
    review_dict = review_governance_summary_tool(
        draft_json=json.dumps(parsed_draft.model_dump(mode="json"), ensure_ascii=False),
        matched_patterns_json=json.dumps(pattern_report.model_dump(mode="json"), ensure_ascii=False),
    )
    governance_review = GovernanceReviewReport.model_validate(review_dict)
    trace.append(
        AdkPipelineTraceStep(
            agent_name="GovernanceReviewerAgent",
            role="品質覆核與防弊摘要代理",
            status="COMPLETED",
            latency_ms=round((time.perf_counter() - t2) * 1000, 2),
            output_summary=(
                f"資料完備度={governance_review.quality_score}/100｜"
                f"待補提醒={len(governance_review.completeness_warnings)}項｜"
                f"防弊提醒={len(governance_review.governance_reminders)}則"
            ),
        )
    )

    # 組裝通過 Pydantic 驗證之候選 KM 素材項目（含 dedup_fingerprint 與 audit_hash_sha256）
    merged_tags = list(dict.fromkeys(parsed_draft.tags + pattern_report.top_missing_tags))
    candidate_raw: Dict[str, Any] = {
        "doc_type": parsed_draft.doc_type,
        "category": parsed_draft.category,
        "case_no": parsed_draft.case_no,
        "title": parsed_draft.title,
        "authority": parsed_draft.authority,
        "agency": parsed_draft.agency,
        "procurement_category": parsed_draft.procurement_category,
        "budget_twd": parsed_draft.budget_twd,
        "case_date": parsed_draft.case_date,
        "outcome": parsed_draft.outcome,
        "dispute_topic": parsed_draft.dispute_topic,
        "summary": governance_review.executive_summary,
        "facts_summary": parsed_draft.facts_summary,
        "decision_or_findings": parsed_draft.decision_or_findings,
        "km_lessons": (
            (override_fields or {}).get("km_lessons")
            or governance_review.km_lessons
        ),
        "governance_reminders": governance_review.governance_reminders,
        "matched_pattern_codes": pattern_report.matched_pattern_codes,
        "matched_patterns": [mp.model_dump(mode="json") for mp in pattern_report.matched_patterns],
        "top_missing_tags": pattern_report.top_missing_tags,
        "law_refs": parsed_draft.law_refs,
        "tags": merged_tags,
        "source_file": (override_fields or {}).get("source_file"),
        "is_seed": False,
        "is_user_added": True,
    }
    hotspot_codes = KM_REPO.get_metadata().get("top_hotspot_codes", [])
    candidate_item = normalize_raw_item(candidate_raw, hotspot_codes=hotspot_codes)

    # --- Step 4: save_km_material_tool (僅於 HITL 確認後落盤) ---
    saved_record: Optional[Dict[str, Any]] = None
    duplicate_detected = False
    duplicate_existing_id: Optional[str] = None
    hitl_committed = False

    t3 = time.perf_counter()
    if hitl_confirm:
        save_res = save_km_material_tool(
            item_payload={
                **candidate_item.model_dump(mode="json"),
                "auto_tag_patterns": False,
            },
            allow_duplicate=allow_duplicate,
            prefer_local=prefer_local,
        )
        duplicate_detected = bool(save_res.get("duplicate_detected", False))
        duplicate_existing_id = save_res.get("existing_id")
        saved_record = save_res.get("record")
        hitl_committed = not duplicate_detected
        trace.append(
            AdkPipelineTraceStep(
                agent_name="save_km_material_tool",
                role="本地原子化持久化工具 (FileLock + os.replace)",
                status="DUPLICATE_SKIPPED" if duplicate_detected else "COMMITTED",
                latency_ms=round((time.perf_counter() - t3) * 1000, 2),
                output_summary=(
                    f"偵測到重複素材（既有 ID: {duplicate_existing_id}），已依去重指紋略過重複寫入"
                    if duplicate_detected
                    else f"已原子寫入 data/km_materials.json（ID: {candidate_item.id}｜SHA-256: {candidate_item.audit_hash_sha256[:12]}…）並重算機關熱點"
                ),
            )
        )
    else:
        trace.append(
            AdkPipelineTraceStep(
                agent_name="save_km_material_tool",
                role="本地原子化持久化工具 (待 HITL 確認)",
                status="AWAITING_HITL",
                latency_ms=round((time.perf_counter() - t3) * 1000, 2),
                output_summary=(
                    f"已完成 Pydantic 驗證與 SHA-256 預算（{candidate_item.audit_hash_sha256[:12]}…），等待 HITL 人工確認後落盤"
                ),
            )
        )

    return KmPipelineResult(
        pipeline_name="km_ingestion_pipeline",
        runtime_mode="google_adk_sdk" if ADK_SDK_INSTALLED else "local_adk_compatible",
        adk_sdk_installed=ADK_SDK_INSTALLED,
        hitl_committed=hitl_committed,
        duplicate_detected=duplicate_detected,
        duplicate_existing_id=duplicate_existing_id,
        parsed_draft=parsed_draft,
        pattern_report=pattern_report,
        governance_review=governance_review,
        candidate_item=candidate_item,
        saved_record=saved_record,
        trace=trace,
    )

