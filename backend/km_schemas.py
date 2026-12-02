# -*- coding: utf-8 -*-
"""
政府採購AI領航員平台 V2.0 - 知識管理 (KM) 素材庫與 ADK 多代理管線 Pydantic Schema
定義：
  1. data/km_materials.json 正式持久化結構（含 metadata 統計中繼資料 ＋ items 嚴格驗證清單）。
  2. ADK 多代理協同管線（CaseParserAgent ➔ ErroneousPatternMatcherAgent ➔ GovernanceReviewerAgent ➔ save_km_material_tool）
     各節點之結構化輸入／輸出 Schema。
  3. 完整相容現有前端 Stage 3 KM 儀表板欄位與原有 JSON 紀錄格式。
"""

from typing import List, Dict, Any, Optional, Literal
from pydantic import BaseModel, Field, field_validator


class MatchedPatternRecord(BaseModel):
    """單一命中「政府採購錯誤行為態樣」結構化證據項目（含信心分數與溯源理由）。"""

    code: str = Field(..., description="錯誤行為態樣代碼，例如 EP-02-02、ARCH-16-04")
    name: str = Field(..., description="態樣類別與項目簡稱")
    category: str = Field(default="", description="所屬大類或工項名稱")
    item_no: str = Field(default="", description="工程會準則序號")
    severity: Literal["CRITICAL", "HIGH", "MEDIUM"] = Field(default="HIGH")
    legal_basis: str = Field(default="", description="相關法令及函釋依據")
    confidence: float = Field(default=0.85, ge=0.0, le=1.0, description="Agent 比對信心分數 (0~1)")
    rationale: str = Field(default="", description="為何符合該錯誤行為態樣之溯源理由")
    is_agency_hotspot: bool = Field(default=False, description="是否屬本機關既有高頻缺失熱點")


class KmMaterialItem(BaseModel):
    """單筆爭議處理（異議／申訴／調解）、函釋或查核／調查報告知識管理素材 Schema。"""

    id: str = Field(..., description="唯一素材編號，例如 KM-2026-0009 或 km-seed-001")
    doc_type: str = Field(
        default="audit_report",
        description="素材類型代碼：pcc_interpretation / dispute_objection / appeal_decision / mediation_case / audit_report / investigation_report",
    )
    category: str = Field(default="稽核／查核報告", description="素材類型中文名稱（供 ADK 與儀表板直讀）")
    case_no: str = Field(default="", description="文號或案號，例如 訴1150012、調1140215、院台調字第1150800192號")
    title: str = Field(..., min_length=1, description="案件或報告標題")
    authority: str = Field(default="行政院公共工程委員會採購申訴審議委員會", description="受理／查核／調查機關")
    agency: str = Field(default="招標機關", description="招標／受查核機關")
    procurement_category: str = Field(default="engineering", description="採購屬性：engineering / property / service")
    budget_twd: float = Field(default=0.0, ge=0.0, description="採購預算金額（新臺幣元）")
    budget_wan: float = Field(default=0.0, ge=0.0, description="採購預算金額（新臺幣萬元）")
    case_date: str = Field(default="", description="結案／報告日期 (YYYY-MM-DD)")
    occurred_date: str = Field(default="", description="發生／結案日期別名（與 ADK Schema 對齊）")
    outcome: str = Field(default="", description="處理結果／審議判斷／糾正結論")
    dispute_topic: str = Field(default="綜合查核與爭議處理", description="爭議爭點或查核主題分類")
    summary: str = Field(default="", description="防弊重點精簡摘要（由 GovernanceReviewerAgent 產出）")
    facts_summary: str = Field(default="", description="案情摘要與事實經過")
    decision_or_findings: str = Field(default="", description="審議判斷／調解建議／查核調查結論")
    km_lessons: str = Field(default="", description="知識管理教訓與後續防弊改善要點")
    governance_reminders: List[str] = Field(default_factory=list, description="後續採購／查核提醒清單")
    matched_pattern_codes: List[str] = Field(default_factory=list, description="命中之錯誤行為態樣代碼清單")
    matched_patterns: List[MatchedPatternRecord] = Field(
        default_factory=list,
        description="含信心分數與溯源理由之結構化錯誤行為態樣清單",
    )
    top_missing_tags: List[str] = Field(default_factory=list, description="高頻缺失主題標籤")
    law_refs: List[str] = Field(default_factory=list, description="引用法令及函釋條文")
    tags: List[str] = Field(default_factory=list, description="檢索標籤")
    source_file: Optional[Dict[str, Any]] = Field(default=None, description="歸檔之原始 PDF／公文檔案中繼資料")
    is_seed: bool = Field(default=False, description="是否為系統預載教案")
    is_user_added: bool = Field(default=True, description="是否為使用者／機關新增累積素材")
    dedup_fingerprint: str = Field(default="", description="去重指紋雜湊（依案號＋類別＋爭點計算）")
    audit_hash_sha256: str = Field(default="", description="SHA-256 不可否認性稽核軌跡雜湊")
    created_at: str = Field(default="", description="建立時間")

    @field_validator("budget_twd", "budget_wan", mode="before")
    @classmethod
    def _coerce_non_negative_float(cls, v: Any) -> float:
        try:
            val = float(v or 0.0)
            return max(0.0, val)
        except Exception:
            return 0.0


class KmRepositoryMetadata(BaseModel):
    """data/km_materials.json 頂層中繼資料與防弊閉環熱點統計。"""

    version: str = Field(default="2.0.0", description="KM Schema 版本號")
    updated_at: str = Field(..., description="最後原子寫入時間 (ISO-8601 +08:00)")
    skill_source: str = Field(
        default="procurement_erroneous_patterns_277",
        description="串接之政府採購錯誤行為態樣 Agent Skill 識別碼",
    )
    total_items: int = Field(default=0, ge=0)
    user_added_items: int = Field(default=0, ge=0)
    total_budget_wan: float = Field(default=0.0, ge=0.0, description="累計涵蓋標案預算規模（萬元）")
    top_hotspot_codes: List[str] = Field(
        default_factory=list,
        description="目前機關高頻缺失 TOP 錯誤態樣代碼（供防弊閉環動態回饋至 Skill 掃描）",
    )


class KmRepositoryDocument(BaseModel):
    """data/km_materials.json 完整根結構（metadata + items）。"""

    metadata: KmRepositoryMetadata
    items: List[KmMaterialItem] = Field(default_factory=list)


# ============================================================================
# ADK 多代理協同管線（km_ingestion_pipeline）各階段結構化 Schema
# ============================================================================

class ParsedCaseDraft(BaseModel):
    """Agent 1 (CaseParserAgent) 輸出：結構化案件草稿。"""

    doc_type: str = "audit_report"
    category: str = "稽核／查核報告"
    case_no: str = ""
    title: str = ""
    authority: str = ""
    agency: str = ""
    procurement_category: str = "engineering"
    budget_twd: float = 0.0
    budget_wan: float = 0.0
    case_date: str = ""
    outcome: str = ""
    dispute_topic: str = ""
    facts_summary: str = ""
    decision_or_findings: str = ""
    law_refs: List[str] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    missing_fields: List[str] = Field(default_factory=list, description="解析時偵測到待人工補齊的欄位")


class PatternMatchReport(BaseModel):
    """Agent 2 (ErroneousPatternMatcherAgent) 輸出：277 項錯誤行為態樣比對結果。"""

    skill_source: str = "procurement_erroneous_patterns_277"
    risk_score: int = 0
    risk_level: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"] = "LOW"
    matched_patterns: List[MatchedPatternRecord] = Field(default_factory=list)
    matched_pattern_codes: List[str] = Field(default_factory=list)
    top_missing_tags: List[str] = Field(default_factory=list)
    hotspot_alerts: List[str] = Field(default_factory=list, description="命中機關既有高頻缺失熱點之預警訊息")


class GovernanceReviewReport(BaseModel):
    """Agent 3 (GovernanceReviewerAgent) 輸出：品質覆核與防弊摘要。"""

    quality_score: int = Field(default=80, ge=0, le=100)
    completeness_warnings: List[str] = Field(default_factory=list)
    executive_summary: str = ""
    km_lessons: str = ""
    governance_reminders: List[str] = Field(default_factory=list)
    hitl_recommended: bool = True
    ready_to_commit: bool = True


class AdkPipelineTraceStep(BaseModel):
    """單一 ADK 子代理執行軌跡記錄。"""

    agent_name: str
    role: str
    status: str = "COMPLETED"
    latency_ms: float = 0.0
    output_summary: str = ""


class KmPipelineResult(BaseModel):
    """ADK km_ingestion_pipeline 完整協同執行輸出。"""

    pipeline_name: str = "km_ingestion_pipeline"
    runtime_mode: str = "local_adk_compatible"
    adk_sdk_installed: bool = False
    hitl_committed: bool = False
    duplicate_detected: bool = False
    duplicate_existing_id: Optional[str] = None
    parsed_draft: ParsedCaseDraft
    pattern_report: PatternMatchReport
    governance_review: GovernanceReviewReport
    candidate_item: KmMaterialItem
    saved_record: Optional[Dict[str, Any]] = None
    trace: List[AdkPipelineTraceStep] = Field(default_factory=list)

