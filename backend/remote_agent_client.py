# -*- coding: utf-8 -*-
"""
GovProAI V2.0 - Google Vertex AI Agent Engine 遠端代理用戶端
功能：
  1. 自動讀取 adk_km_agent/.env（與系統環境變數整合，絕不外洩金鑰或 Token）。
  2. 提供快速離線狀態檢核 get_remote_agent_status()，供本機前端顯示雲端連線資訊。
  3. 透過 vertexai.agent_engines.get(...) 執行雲端多代理推理與多輪 Session 對話，
     並結構化解析每個子代理（CaseParserAgent / ErroneousPatternMatcherAgent / GovernanceReviewerAgent）
     的工具呼叫軌跡與最終回應文本。
"""

from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import os
import time
import warnings

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = BASE_DIR / "adk_km_agent" / ".env"

_CACHED_REMOTE_APPS: Dict[Tuple[str, str, str], Any] = {}


def _read_dotenv_values(env_path: Path = DEFAULT_ENV_FILE) -> Dict[str, str]:
    """零依賴讀取 .env 檔案鍵值（不覆寫既有系統環境變數）。"""
    values: Dict[str, str] = {}
    if not env_path.exists():
        return values
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key:
                values[key] = val
    except OSError:
        return values
    return values


def _get_config_value(key: str, default: str = "", env_path: Path = DEFAULT_ENV_FILE) -> str:
    env_val = os.getenv(key, "").strip()
    if env_val:
        return env_val
    file_vals = _read_dotenv_values(env_path)
    return (file_vals.get(key) or default).strip()


def _get_installed_version(package_name: str) -> str:
    try:
        return importlib_metadata.version(package_name)
    except importlib_metadata.PackageNotFoundError:
        return ""


def _extract_short_engine_id(resource_name: str) -> str:
    if not resource_name:
        return ""
    parts = [p for p in resource_name.strip().split("/") if p]
    return parts[-1] if parts else resource_name.strip()


def get_remote_agent_status(env_path: Path = DEFAULT_ENV_FILE) -> Dict[str, Any]:
    """
    快速檢核 Vertex AI Agent Engine 雲端設定狀態（不發送網路請求、不洩露機敏金鑰）。
    """
    project = _get_config_value("GOOGLE_CLOUD_PROJECT", "", env_path)
    location = _get_config_value("GOOGLE_CLOUD_LOCATION", "us-central1", env_path)
    agent_engine_id = _get_config_value("AGENT_ENGINE_ID", "", env_path)
    display_name = _get_config_value(
        "ADK_DISPLAY_NAME", "GovProAI-KM-ErroneousPatterns-Agent", env_path
    )
    model_name = _get_config_value("GOVPRO_ADK_MODEL", "gemini-2.5-flash", env_path)
    aiplatform_ver = _get_installed_version("google-cloud-aiplatform")
    adk_ver = _get_installed_version("google-adk")

    valid_project = bool(project) and project != "your-gcp-project-id"
    valid_engine = bool(agent_engine_id) and "reasoningEngines/" in agent_engine_id
    configured = valid_project and valid_engine

    short_id = _extract_short_engine_id(agent_engine_id)
    console_url = (
        f"https://console.cloud.google.com/vertex-ai/agents/agent-engines?project={project}"
        if valid_project
        else ""
    )

    return {
        "configured": configured,
        "ready": configured and bool(aiplatform_ver),
        "sdk_installed": bool(aiplatform_ver),
        "aiplatform_version": aiplatform_ver,
        "adk_version": adk_ver,
        "project": project if valid_project else "",
        "location": location,
        "agent_engine_id": agent_engine_id if valid_engine else "",
        "agent_engine_short_id": short_id if valid_engine else "",
        "display_name": display_name,
        "model": model_name,
        "console_url": console_url,
        "env_file_exists": env_path.exists(),
    }


def _get_remote_app(project: str, location: str, resource_name: str) -> Any:
    cache_key = (project, location, resource_name)
    if cache_key in _CACHED_REMOTE_APPS:
        return _CACHED_REMOTE_APPS[cache_key]

    try:
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore", message=r".*Post-Quantum Cryptography.*", category=FutureWarning
            )
            import vertexai
            from vertexai import agent_engines
    except ImportError as exc:
        raise RuntimeError(
            "尚未安裝 google-cloud-aiplatform[adk,agent_engines]，請執行："
            ' pip install "google-cloud-aiplatform[adk,agent_engines]"'
        ) from exc

    vertexai.init(project=project, location=location)
    remote_app = agent_engines.get(resource_name)
    _CACHED_REMOTE_APPS[cache_key] = remote_app
    return remote_app


def _parse_stream_event(event: Any, step_index: int) -> Dict[str, Any]:
    """將 Vertex AI Agent Engine stream_query 單筆事件標準化為乾淨可顯示之軌跡物件。"""
    if not isinstance(event, dict):
        return {
            "step": step_index,
            "author": "agent",
            "tool_calls": [],
            "tool_responses": [],
            "text": str(event),
        }

    author = str(event.get("author") or "govpro_km_root_agent")
    content = event.get("content") or {}
    parts = content.get("parts") if isinstance(content, dict) else []
    text_chunks: List[str] = []
    tool_calls: List[str] = []
    tool_responses: List[str] = []

    for part in parts or []:
        if not isinstance(part, dict):
            continue
        if part.get("text"):
            text_chunks.append(str(part["text"]).strip())
        fc = part.get("function_call") or part.get("functionCall")
        if isinstance(fc, dict) and fc.get("name"):
            tool_calls.append(str(fc["name"]))
        fr = part.get("function_response") or part.get("functionResponse")
        if isinstance(fr, dict) and fr.get("name"):
            tool_responses.append(str(fr["name"]))

    return {
        "step": step_index,
        "author": author,
        "tool_calls": tool_calls,
        "tool_responses": tool_responses,
        "text": "\n".join([t for t in text_chunks if t]).strip(),
    }


def query_remote_agent_engine(
    message: str,
    user_id: str = "govpro-auditor",
    session_id: str = "",
    project: str = "",
    location: str = "",
    agent_engine_id: str = "",
    env_path: Path = DEFAULT_ENV_FILE,
) -> Dict[str, Any]:
    """
    呼叫已部署於 GCP Vertex AI Agent Engine 的 GovProAI 多代理系統並回傳結構化執行軌跡。
    """
    clean_msg = (message or "").strip()
    if not clean_msg:
        raise ValueError("查詢內容不可為空。")

    status = get_remote_agent_status(env_path=env_path)
    proj = (project or status["project"]).strip()
    loc = (location or status["location"] or "us-central1").strip()
    res_name = (agent_engine_id or status["agent_engine_id"]).strip()

    if not proj:
        raise ValueError("尚未設定 GOOGLE_CLOUD_PROJECT，請於 adk_km_agent/.env 或參數指定。")
    if not res_name:
        raise ValueError(
            "尚未設定 AGENT_ENGINE_ID，請先完成 deploy_agent_engine.py 部署並填入 adk_km_agent/.env。"
        )

    t0 = time.perf_counter()
    remote_app = _get_remote_app(proj, loc, res_name)

    active_session_id = (session_id or "").strip()
    if not active_session_id:
        created = remote_app.create_session(user_id=user_id)
        if isinstance(created, dict):
            active_session_id = str(created.get("id") or created.get("session_id") or "")
        else:
            active_session_id = str(getattr(created, "id", "") or "")
        if not active_session_id:
            raise RuntimeError("無法建立 Vertex AI Agent Engine 對話 Session。")

    parsed_events: List[Dict[str, Any]] = []
    text_outputs: List[str] = []
    step_idx = 0

    for raw_event in remote_app.stream_query(
        user_id=user_id,
        session_id=active_session_id,
        message=clean_msg,
    ):
        step_idx += 1
        parsed = _parse_stream_event(raw_event, step_idx)
        parsed_events.append(parsed)
        if parsed["text"]:
            text_outputs.append(parsed["text"])

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    final_response = text_outputs[-1] if text_outputs else "（雲端代理未回傳文字內容，請檢視工具執行軌跡或 GCP Cloud Trace。）"

    return {
        "status": "ok",
        "runtime_mode": "vertex_ai_agent_engine",
        "project": proj,
        "location": loc,
        "agent_engine_id": res_name,
        "agent_engine_short_id": _extract_short_engine_id(res_name),
        "user_id": user_id,
        "session_id": active_session_id,
        "latency_ms": latency_ms,
        "final_response": final_response,
        "all_text_responses": text_outputs,
        "events": parsed_events,
        "console_url": f"https://console.cloud.google.com/vertex-ai/agents/agent-engines?project={proj}",
    }

