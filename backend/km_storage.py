# -*- coding: utf-8 -*-
"""
政府採購AI領航員平台 V2.0 - data/km_materials.json 原子化本地持久化與並發鎖定引擎
功能特色：
  1. 跨平台檔案鎖定（filelock.FileLock）＋ 同目錄暫存檔 fsync ＋ os.replace 原子替換，避免多執行緒／多程序並發寫入損毀 JSON。
  2. 嚴格以 Pydantic KmRepositoryDocument (metadata + items) 驗證寫入資料。
  3. 100% 無痛向下相容自動遷移：自動將舊版頂層 List 格式之 data/km_materials.json 升級為 {metadata, items} 結構並完整保留所有既有機關案例。
  4. 內建去重指紋（dedup_fingerprint）檢核、SHA-256 不可否認稽核軌跡雜湊（audit_hash_sha256）與防弊閉環高頻熱點重算。
"""

from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
import datetime
import hashlib
import json
import os
import re
import uuid

from filelock import FileLock

from backend.erroneous_patterns_skill import ERRONEOUS_PATTERNS_BY_CODE
from backend.km_schemas import (
    KmMaterialItem,
    KmRepositoryMetadata,
    KmRepositoryDocument,
    MatchedPatternRecord,
)

TZ_TAIPEI = datetime.timezone(datetime.timedelta(hours=8))

DOC_TYPE_CATEGORY_MAP: Dict[str, str] = {
    "pcc_interpretation": "工程會函釋",
    "dispute_objection": "異議處理",
    "appeal_decision": "申訴審議判斷",
    "mediation_case": "履約調解",
    "audit_report": "稽核／查核報告",
    "investigation_report": "監察／調查報告",
}


def now_taipei_iso() -> str:
    """回傳臺灣時區 (+08:00) ISO-8601 時間戳記。"""
    return datetime.datetime.now(TZ_TAIPEI).replace(microsecond=0).isoformat()


def compute_dedup_fingerprint(
    doc_type: str,
    case_no: str,
    title: str,
    dispute_topic: str = "",
) -> str:
    """依案號＋來源類別＋標題／爭點正規化計算去重指紋（避免重複寫入同筆素材）。"""
    norm_case = re.sub(r"\s+", "", (case_no or "").strip().lower())
    norm_title = re.sub(r"[\s【】\[\]（）()：:、，。]+", "", (title or "").strip().lower())
    norm_topic = re.sub(r"\s+", "", (dispute_topic or "").strip().lower())
    # 若為自動產生的日期流水案號 (KM-YYYYMMDD / DOC-YYYYMMDD)，改以類別＋標題為主
    if re.match(r"^(km|doc)-\d{8}$", norm_case):
        canonical = f"{doc_type.lower()}|TITLE={norm_title}"
    else:
        canonical = f"{doc_type.lower()}|NO={norm_case}|TITLE={norm_title[:40]}|TOPIC={norm_topic[:24]}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def compute_item_audit_sha256(item_dict: Dict[str, Any]) -> str:
    """計算單筆 KM 素材之 SHA-256 稽核軌跡指紋（涵蓋核心欄位與命中態樣）。"""
    canonical_obj = {
        "id": item_dict.get("id", ""),
        "doc_type": item_dict.get("doc_type", ""),
        "case_no": item_dict.get("case_no", ""),
        "title": item_dict.get("title", ""),
        "agency": item_dict.get("agency", ""),
        "budget_twd": float(item_dict.get("budget_twd") or 0.0),
        "case_date": item_dict.get("case_date", ""),
        "facts_summary": item_dict.get("facts_summary", ""),
        "decision_or_findings": item_dict.get("decision_or_findings", ""),
        "matched_pattern_codes": sorted(item_dict.get("matched_pattern_codes") or []),
    }
    raw = json.dumps(canonical_obj, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_matched_pattern_records(
    codes: List[str],
    existing_records: Optional[List[Dict[str, Any]]] = None,
    hotspot_codes: Optional[List[str]] = None,
) -> List[MatchedPatternRecord]:
    """將錯誤行為態樣代碼補齊為結構化 MatchedPatternRecord（保留既有信心分數與溯源理由）。"""
    existing_map: Dict[str, Dict[str, Any]] = {}
    for rec in existing_records or []:
        if isinstance(rec, dict) and rec.get("code"):
            existing_map[str(rec["code"])] = rec

    hotspot_set = set(hotspot_codes or [])
    result: List[MatchedPatternRecord] = []
    seen = set()
    for code in codes or []:
        c = str(code).strip()
        if not c or c in seen:
            continue
        seen.add(c)
        meta = ERRONEOUS_PATTERNS_BY_CODE.get(c)
        prev = existing_map.get(c, {})
        if meta:
            result.append(
                MatchedPatternRecord(
                    code=c,
                    name=prev.get("name") or f"{meta['category']} {meta['item_no']}".strip(),
                    category=meta["category"],
                    item_no=meta["item_no"],
                    severity=meta["severity"],
                    legal_basis=meta["legal_basis"],
                    confidence=float(prev.get("confidence", 0.90 if meta["severity"] == "CRITICAL" else 0.84)),
                    rationale=prev.get("rationale") or f"符合工程會準則【{meta['category']} {meta['item_no']}】：{meta['pattern'][:100]}",
                    is_agency_hotspot=(c in hotspot_set) or bool(prev.get("is_agency_hotspot", False)),
                )
            )
        else:
            result.append(
                MatchedPatternRecord(
                    code=c,
                    name=prev.get("name") or c,
                    category=prev.get("category") or "自訂錯誤行為態樣",
                    item_no=prev.get("item_no") or "",
                    severity=prev.get("severity") if prev.get("severity") in ("CRITICAL", "HIGH", "MEDIUM") else "HIGH",
                    legal_basis=prev.get("legal_basis") or "政府採購法相關規定",
                    confidence=float(prev.get("confidence", 0.80)),
                    rationale=prev.get("rationale") or "由稽核人員或 ADK 代理標註之錯誤行為態樣代碼。",
                    is_agency_hotspot=(c in hotspot_set),
                )
            )
    return result


def normalize_raw_item(raw: Dict[str, Any], hotspot_codes: Optional[List[str]] = None) -> KmMaterialItem:
    """將任意舊版或新版 dict 正規化並以 Pydantic KmMaterialItem 嚴格驗證。"""
    doc_type = str(raw.get("doc_type") or "audit_report").strip()
    category = str(raw.get("category") or DOC_TYPE_CATEGORY_MAP.get(doc_type, "稽核／查核報告"))

    budget_twd = float(raw.get("budget_twd") or 0.0)
    if budget_twd == 0.0 and raw.get("budget_wan"):
        budget_twd = float(raw["budget_wan"]) * 10_000.0
    budget_wan = round(budget_twd / 10_000.0, 2)

    case_date = str(raw.get("case_date") or raw.get("occurred_date") or datetime.date.today().isoformat()).strip()
    is_seed = bool(raw.get("is_seed", False))
    is_user_added = bool(raw["is_user_added"]) if "is_user_added" in raw else (not is_seed)

    # 彙整 matched_pattern_codes 與 matched_patterns
    raw_mp = raw.get("matched_patterns") or []
    codes = list(raw.get("matched_pattern_codes") or [])
    for mp in raw_mp:
        if isinstance(mp, dict) and mp.get("code") and mp["code"] not in codes:
            codes.append(mp["code"])
        elif isinstance(mp, MatchedPatternRecord) and mp.code not in codes:
            codes.append(mp.code)

    mp_dicts = [
        mp.model_dump() if isinstance(mp, MatchedPatternRecord) else mp
        for mp in raw_mp
        if isinstance(mp, (dict, MatchedPatternRecord))
    ]
    matched_patterns = build_matched_pattern_records(codes, mp_dicts, hotspot_codes=hotspot_codes)

    facts_summary = str(raw.get("facts_summary") or "").strip()
    decision_or_findings = str(raw.get("decision_or_findings") or "").strip()
    summary = str(raw.get("summary") or "").strip()
    if not summary:
        src_txt = decision_or_findings or facts_summary or str(raw.get("title", ""))
        summary = (src_txt[:160] + "…") if len(src_txt) > 160 else src_txt

    top_missing_tags = list(raw.get("top_missing_tags") or [])
    if not top_missing_tags:
        inferred_tags: List[str] = []
        for mp in matched_patterns:
            short_cat = re.sub(r"^[一二三四五六七八九十]+、", "", mp.category).split("｜")[0].strip()
            if short_cat and short_cat not in inferred_tags:
                inferred_tags.append(short_cat)
        top_missing_tags = inferred_tags[:5]

    base_dict: Dict[str, Any] = {
        "id": str(raw.get("id") or f"KM-{datetime.datetime.now().year}-{uuid.uuid4().hex[:6].upper()}"),
        "doc_type": doc_type,
        "category": category,
        "case_no": str(raw.get("case_no") or "").strip() or f"KM-{datetime.datetime.now().strftime('%Y%m%d')}",
        "title": str(raw.get("title") or "未命名知識管理素材").strip(),
        "authority": str(raw.get("authority") or "機關採購稽核／審議單位").strip(),
        "agency": str(raw.get("agency") or "招標機關").strip(),
        "procurement_category": str(raw.get("procurement_category") or "engineering").strip(),
        "budget_twd": budget_twd,
        "budget_wan": budget_wan,
        "case_date": case_date,
        "occurred_date": case_date,
        "outcome": str(raw.get("outcome") or "已登錄知識庫列管追蹤").strip(),
        "dispute_topic": str(raw.get("dispute_topic") or "綜合查核與爭議處理").strip(),
        "summary": summary,
        "facts_summary": facts_summary,
        "decision_or_findings": decision_or_findings,
        "km_lessons": str(raw.get("km_lessons") or "").strip(),
        "governance_reminders": list(raw.get("governance_reminders") or []),
        "matched_pattern_codes": [m.code for m in matched_patterns],
        "matched_patterns": [m.model_dump() for m in matched_patterns],
        "top_missing_tags": top_missing_tags,
        "law_refs": list(raw.get("law_refs") or []),
        "tags": list(raw.get("tags") or []),
        "source_file": raw.get("source_file") or None,
        "is_seed": is_seed,
        "is_user_added": is_user_added,
        "created_at": str(raw.get("created_at") or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    }

    base_dict["dedup_fingerprint"] = str(raw.get("dedup_fingerprint") or "").strip() or compute_dedup_fingerprint(
        doc_type=base_dict["doc_type"],
        case_no=base_dict["case_no"],
        title=base_dict["title"],
        dispute_topic=base_dict["dispute_topic"],
    )
    base_dict["audit_hash_sha256"] = str(raw.get("audit_hash_sha256") or "").strip() or compute_item_audit_sha256(base_dict)

    return KmMaterialItem.model_validate(base_dict)


def recompute_metadata(items: List[KmMaterialItem]) -> KmRepositoryMetadata:
    """根據目前 items 清單重新計算頂層 metadata 統計與機關高頻熱點代碼。"""
    pattern_counts: Dict[str, int] = {}
    total_budget_twd = 0.0
    user_added = 0
    for it in items:
        total_budget_twd += float(it.budget_twd or 0.0)
        if it.is_user_added:
            user_added += 1
        for code in it.matched_pattern_codes:
            pattern_counts[code] = pattern_counts.get(code, 0) + 1

    top_hotspots = [
        code for code, _ in sorted(pattern_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
    ]
    return KmRepositoryMetadata(
        version="2.0.0",
        updated_at=now_taipei_iso(),
        skill_source="procurement_erroneous_patterns_277",
        total_items=len(items),
        user_added_items=user_added,
        total_budget_wan=round(total_budget_twd / 10_000.0, 2),
        top_hotspot_codes=top_hotspots,
    )


def _atomic_write_json(target_path: Path, doc: KmRepositoryDocument) -> None:
    """寫入同目錄暫存檔 ➔ fsync 落盤 ➔ os.replace 原子替換，避免斷電或並發損毀 JSON。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{target_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    tmp_path = target_path.parent / tmp_name
    payload_str = json.dumps(doc.model_dump(mode="json"), ensure_ascii=False, indent=2)
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(payload_str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _get_lock(data_file: Path) -> FileLock:
    data_file.parent.mkdir(parents=True, exist_ok=True)
    return FileLock(str(data_file) + ".lock", timeout=10)


def _read_unlocked(data_file: Path, seed_factory) -> Tuple[KmRepositoryDocument, bool]:
    """在持有 FileLock 的前提下讀取並驗證 data/km_materials.json；若為舊版 List 格式則自動遷移。"""
    migrated = False
    if not data_file.exists():
        seed_raw = seed_factory()
        items = [normalize_raw_item(r) for r in seed_raw]
        doc = KmRepositoryDocument(metadata=recompute_metadata(items), items=items)
        _atomic_write_json(data_file, doc)
        return doc, True

    try:
        raw_text = data_file.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except Exception:
        seed_raw = seed_factory()
        items = [normalize_raw_item(r) for r in seed_raw]
        doc = KmRepositoryDocument(metadata=recompute_metadata(items), items=items)
        _atomic_write_json(data_file, doc)
        return doc, True

    if isinstance(parsed, list):
        # 舊版 List 格式 ➔ 自動無痛升級為 {metadata, items}
        items = [normalize_raw_item(r) for r in parsed if isinstance(r, dict)]
        doc = KmRepositoryDocument(metadata=recompute_metadata(items), items=items)
        _atomic_write_json(data_file, doc)
        migrated = True
        return doc, migrated

    if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
        items = [normalize_raw_item(r) for r in parsed["items"] if isinstance(r, dict)]
        meta_raw = parsed.get("metadata")
        if isinstance(meta_raw, dict):
            try:
                meta = KmRepositoryMetadata.model_validate(meta_raw)
            except Exception:
                meta = recompute_metadata(items)
                migrated = True
        else:
            meta = recompute_metadata(items)
            migrated = True
        doc = KmRepositoryDocument(metadata=meta, items=items)
        if migrated:
            _atomic_write_json(data_file, doc)
        return doc, migrated

    seed_raw = seed_factory()
    items = [normalize_raw_item(r) for r in seed_raw]
    doc = KmRepositoryDocument(metadata=recompute_metadata(items), items=items)
    _atomic_write_json(data_file, doc)
    return doc, True


def load_km_document(data_file: Path, seed_factory) -> KmRepositoryDocument:
    """執行緒／行程安全地讀取並驗證 KmRepositoryDocument。"""
    with _get_lock(data_file):
        doc, _ = _read_unlocked(data_file, seed_factory)
        return doc


def append_km_item_atomic(
    data_file: Path,
    seed_factory,
    raw_item: Dict[str, Any],
    allow_duplicate: bool = False,
) -> Dict[str, Any]:
    """
    原子化新增一筆 KM 素材至 data/km_materials.json：
      - 取得 FileLock 鎖定
      - 驗證 Pydantic Schema 並補齊 dedup_fingerprint 與 audit_hash_sha256
      - 檢查是否重複（案號＋類別＋爭點指紋）
      - 重算頂層 metadata（含機關高頻熱點回饋清單）
      - 以暫存檔 fsync + os.replace 原子落盤
    """
    with _get_lock(data_file):
        doc, _ = _read_unlocked(data_file, seed_factory)
        hotspot_codes = doc.metadata.top_hotspot_codes
        candidate = normalize_raw_item(raw_item, hotspot_codes=hotspot_codes)

        if not allow_duplicate:
            for existing in doc.items:
                if existing.dedup_fingerprint == candidate.dedup_fingerprint:
                    return {
                        "status": "duplicate",
                        "duplicate_detected": True,
                        "existing_id": existing.id,
                        "item": existing,
                        "metadata": doc.metadata,
                    }

        next_items = [candidate] + list(doc.items)
        next_meta = recompute_metadata(next_items)
        # 更新新項目的熱點標記後再寫盤
        hotspot_set = set(next_meta.top_hotspot_codes)
        for mp in candidate.matched_patterns:
            mp.is_agency_hotspot = mp.code in hotspot_set

        next_doc = KmRepositoryDocument(metadata=next_meta, items=next_items)
        _atomic_write_json(data_file, next_doc)
        return {
            "status": "created",
            "duplicate_detected": False,
            "existing_id": None,
            "item": candidate,
            "metadata": next_meta,
        }


def delete_km_item_atomic(
    data_file: Path,
    seed_factory,
    material_id: str,
) -> Tuple[bool, Optional[KmRepositoryMetadata]]:
    """原子化刪除指定 ID 之 KM 素材並同步重算 metadata。"""
    with _get_lock(data_file):
        doc, _ = _read_unlocked(data_file, seed_factory)
        next_items = [it for it in doc.items if it.id != material_id]
        if len(next_items) == len(doc.items):
            return False, doc.metadata
        next_meta = recompute_metadata(next_items)
        next_doc = KmRepositoryDocument(metadata=next_meta, items=next_items)
        _atomic_write_json(data_file, next_doc)
        return True, next_meta


def get_hotspot_frequency_map(data_file: Path, seed_factory) -> Dict[str, int]:
    """取得目前 data/km_materials.json 累積之錯誤態樣頻次對照表（供防弊閉環回饋使用）。"""
    doc = load_km_document(data_file, seed_factory)
    freq: Dict[str, int] = {}
    for it in doc.items:
        for code in it.matched_pattern_codes:
            freq[code] = freq.get(code, 0) + 1
    return freq

