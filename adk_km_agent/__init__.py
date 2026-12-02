# -*- coding: utf-8 -*-
"""
GovProAI V2.0 - Google ADK KM 知識管理與防弊標註代理套件入口
依 Google ADK 慣例匯出 `root_agent`，可直接以 `adk web`、`adk run` 或 Vertex AI Agent Runtime 載入部署；
同時匯出 `run_km_ingestion_pipeline` 供 GovProAI 本地 FastAPI 內網服務零依賴離線呼叫。
"""

from adk_km_agent.agent import (
    ADK_SDK_INSTALLED,
    root_agent,
    km_ingestion_pipeline,
    get_adk_pipeline_blueprint,
    run_km_ingestion_pipeline,
)

__all__ = [
    "ADK_SDK_INSTALLED",
    "root_agent",
    "km_ingestion_pipeline",
    "get_adk_pipeline_blueprint",
    "run_km_ingestion_pipeline",
]
