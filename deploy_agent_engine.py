# -*- coding: utf-8 -*-
"""
GovProAI V2.0 — Google Vertex AI Agent Engine (Agent Runtime) 一鍵部署腳本
功能：
  1. 自動讀取 adk_km_agent/.env（無須額外套件）並支援 CLI 參數覆寫。
  2. 透過 extra_packages 一併打包 adk_km_agent/、backend/ 與 skills/，避免雲端找不到相依模組。
  3. 自動注入 GOVPRO_ADK_MODEL、KM_LOCAL_WEBHOOK_URL 與 KM_WEBHOOK_API_TOKEN 保護機制。
  4. 支援 `--dry-run` 先於本機檢核設定、套件路徑與 root_agent，確認無誤再實際上雲；
     支援 `--agent-engine-id` 原地更新既有 Agent Engine 實例，避免重複建立資源。

使用範例：
  # 1. 先執行乾跑檢核（不連線 GCP）
  python deploy_agent_engine.py --dry-run

  # 2. 首次部署至 Vertex AI Agent Engine
  python deploy_agent_engine.py --project my-gcp-project --staging-bucket gs://my-gcp-project-adk-staging

  # 3. 原地更新既有部署
  python deploy_agent_engine.py --agent-engine-id projects/.../reasoningEngines/...
"""

from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Dict, List
import argparse
import os
import sys
import warnings

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = BASE_DIR / "adk_km_agent" / ".env"

REQUIRED_EXTRA_PACKAGES: List[str] = [
    "./adk_km_agent",
    "./backend",
    "./skills",
]

def get_installed_version(package_name: str) -> str:
    """查詢已安裝套件版本；未安裝時回傳空字串。"""
    try:
        return importlib_metadata.version(package_name)
    except importlib_metadata.PackageNotFoundError:
        return ""


def build_runtime_requirements() -> List[str]:
    """
    動態釘選與本機序列化（cloudpickle）完全一致之核心套件版本，
    避免 Vertex AI Agent Engine 容器因預裝舊版 google-adk 導致
    `ModuleNotFoundError: No module named 'google.adk.utils._callable_utils'`。
    """
    aiplatform_ver = get_installed_version("google-cloud-aiplatform")
    adk_ver = get_installed_version("google-adk")
    pydantic_ver = get_installed_version("pydantic")
    cloudpickle_ver = get_installed_version("cloudpickle")

    return [
        (
            f"google-cloud-aiplatform[adk,agent_engines]=={aiplatform_ver}"
            if aiplatform_ver
            else "google-cloud-aiplatform[adk,agent_engines]>=1.95.0"
        ),
        f"google-adk=={adk_ver}" if adk_ver else "google-adk>=1.5.0",
        f"pydantic=={pydantic_ver}" if pydantic_ver else "pydantic>=2.6.0",
        f"cloudpickle=={cloudpickle_ver}" if cloudpickle_ver else "cloudpickle>=3.0.0",
        "filelock>=3.13.0",
        "httpx>=0.27.0",
        "pypdf>=4.0.0",
    ]


RUNTIME_REQUIREMENTS: List[str] = build_runtime_requirements()


def load_dotenv_file(env_path: Path) -> Dict[str, str]:
    """零依賴簡易 .env 解析器，僅補入尚未於系統環境變數設定之鍵值。"""
    loaded: Dict[str, str] = {}
    if not env_path.exists():
        return loaded
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            loaded[key] = val
            if key not in os.environ and val:
                os.environ[key] = val
    return loaded


def validate_extra_packages() -> List[str]:
    missing: List[str] = []
    for rel in REQUIRED_EXTRA_PACKAGES:
        if not (BASE_DIR / rel).exists():
            missing.append(rel)
    return missing


def build_runtime_env_vars(model_name: str, webhook_url: str, webhook_token: str) -> Dict[str, str]:
    env_vars: Dict[str, str] = {
        "GOVPRO_ADK_MODEL": model_name,
    }
    if webhook_url:
        env_vars["KM_LOCAL_WEBHOOK_URL"] = webhook_url
    if webhook_token:
        env_vars["KM_WEBHOOK_API_TOKEN"] = webhook_token
    timeout_val = os.getenv("KM_WEBHOOK_TIMEOUT_SEC", "").strip()
    if timeout_val:
        env_vars["KM_WEBHOOK_TIMEOUT_SEC"] = timeout_val
    return env_vars


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="將 GovProAI V2.0 階段三 KM 多代理套件 (adk_km_agent) 部署至 Vertex AI Agent Engine。"
    )
    parser.add_argument("--env-file", default=str(DEFAULT_ENV_FILE), help="環境變數 .env 路徑（預設 adk_km_agent/.env）")
    parser.add_argument("--project", default="", help="GCP Project ID（覆寫 GOOGLE_CLOUD_PROJECT）")
    parser.add_argument("--location", default="", help="GCP Region（覆寫 GOOGLE_CLOUD_LOCATION，預設 us-central1）")
    parser.add_argument("--staging-bucket", default="", help="GCS Staging Bucket（如 gs://my-bucket）")
    parser.add_argument("--display-name", default="", help="Agent Engine 顯示名稱")
    parser.add_argument("--agent-engine-id", default="", help="既有 Agent Engine Resource Name（有填則執行原地更新）")
    parser.add_argument("--model", default="", help="LLM 模型名稱（預設 gemini-2.5-flash）")
    parser.add_argument("--dry-run", action="store_true", help="僅檢核設定、套件完整性與 ADK 代理物件，不實際呼叫 GCP API")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    env_path = Path(args.env_file)
    load_dotenv_file(env_path)

    project = (args.project or os.getenv("GOOGLE_CLOUD_PROJECT", "")).strip()
    location = (args.location or os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")).strip()
    staging_bucket = (args.staging_bucket or os.getenv("GOOGLE_CLOUD_STAGING_BUCKET", "")).strip()
    display_name = (args.display_name or os.getenv("ADK_DISPLAY_NAME", "GovProAI-KM-ErroneousPatterns-Agent")).strip()
    agent_engine_id = (args.agent_engine_id or os.getenv("AGENT_ENGINE_ID", "")).strip()
    model_name = (args.model or os.getenv("GOVPRO_ADK_MODEL", "gemini-2.5-flash")).strip()
    webhook_url = os.getenv("KM_LOCAL_WEBHOOK_URL", "").strip()
    webhook_token = os.getenv("KM_WEBHOOK_API_TOKEN", "").strip()

    # 1. 檢核相依目錄完整性
    missing_pkgs = validate_extra_packages()
    if missing_pkgs:
        print(f"[ERROR] 缺少必要打包目錄：{', '.join(missing_pkgs)}")
        return 1

    # 2. 載入 adk_km_agent 檢核 root_agent
    sys.path.insert(0, str(BASE_DIR))
    from adk_km_agent import ADK_SDK_INSTALLED, root_agent

    runtime_env = build_runtime_env_vars(model_name, webhook_url, webhook_token)
    masked_env = {
        k: ("***MASKED***" if "TOKEN" in k or "KEY" in k else v)
        for k, v in runtime_env.items()
    }

    adk_ver = get_installed_version("google-adk")
    aiplatform_ver = get_installed_version("google-cloud-aiplatform")

    runtime_requirements = build_runtime_requirements()

    print("=" * 72)
    print(" 🚀 GovProAI V2.0 — Vertex AI Agent Engine 部署設定檢核")
    print("=" * 72)
    print(f" • Env 檔案       : {env_path} ({'已載入' if env_path.exists() else '未建立，使用系統環境/CLI參數'})")
    print(f" • GCP Project    : {project or '(尚未設定)'}")
    print(f" • GCP Location   : {location}")
    print(f" • Staging Bucket : {staging_bucket or '(尚未設定)'}")
    print(f" • Display Name   : {display_name}")
    print(f" • 部署模式       : {'原地更新 (' + agent_engine_id + ')' if agent_engine_id else '新建 Agent Engine 實例'}")
    print(
        f" • ADK SDK 狀態   : "
        f"{f'已安裝 google-adk {adk_ver}' if ADK_SDK_INSTALLED else '未安裝 google-adk（請執行 pip install google-adk）'}"
    )
    print(
        f" • Vertex AI SDK  : "
        f"{f'已安裝 google-cloud-aiplatform {aiplatform_ver}' if aiplatform_ver else '未安裝 google-cloud-aiplatform[adk,agent_engines]'}"
    )
    print(f" • 雲端鎖定套件   : {', '.join(runtime_requirements)}")
    print(f" • 打包目錄       : {', '.join(REQUIRED_EXTRA_PACKAGES)}")
    print(f" • 雲端環境變數   : {masked_env}")
    if webhook_url and not webhook_token:
        print(" ⚠️  [資安提醒] 已設定 KM_LOCAL_WEBHOOK_URL 但未設定 KM_WEBHOOK_API_TOKEN，內網 /api/stage3/km/webhook 將拒絕連線！")
    if webhook_url:
        if any(host in webhook_url for host in ("://10.", "://192.168.", "://127.", "://localhost")):
            print(" ⚠️  [網路提醒] KM_LOCAL_WEBHOOK_URL 指向私有內網 IP，GCP 雲端將無法直接回寫；若暫不回寫可先註解此欄位。")
        if "/api/stage3/km/materials" in webhook_url:
            print(" ⚠️  [路徑提醒] 受 Token 保護之 Webhook 端點應為 /api/stage3/km/webhook（而非 /api/stage3/km/materials）。")
    print("=" * 72)

    if args.dry_run:
        print("[OK] --dry-run 檢核通過（未發送 GCP 部署請求）。")
        return 0

    # 3. 正式部署前檢核必要參數與 SDK
    if not project or project == "your-gcp-project-id":
        print("[ERROR] 請於 adk_km_agent/.env 或 --project 指定有效的 GCP Project ID。")
        return 1
    if not staging_bucket or "your-gcp-project-id" in staging_bucket:
        print("[ERROR] 請於 adk_km_agent/.env 或 --staging-bucket 指定有效的 GCS Bucket（例如 gs://my-bucket）。")
        return 1
    if not ADK_SDK_INSTALLED:
        print("[ERROR] 尚未安裝 google-adk，請先執行：pip install google-adk google-cloud-aiplatform[adk,agent_engines]")
        return 1

    try:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=r".*Post-Quantum Cryptography.*", category=FutureWarning)
            import vertexai
            from vertexai import agent_engines
    except ImportError:
        print("[ERROR] 尚未安裝 google-cloud-aiplatform[adk,agent_engines]，請先安裝後重試。")
        return 1

    vertexai.init(
        project=project,
        location=location,
        staging_bucket=staging_bucket,
    )

    app_to_deploy = (
        agent_engines.AdkApp(agent=root_agent, enable_tracing=True)
        if hasattr(agent_engines, "AdkApp")
        else root_agent
    )

    if agent_engine_id:
        print(f"⏳ 正在原地更新既有 Agent Engine：{agent_engine_id} ...")
        remote_app = agent_engines.update(
            resource_name=agent_engine_id,
            agent_engine=app_to_deploy,
            display_name=display_name,
            requirements=runtime_requirements,
            extra_packages=REQUIRED_EXTRA_PACKAGES,
            env_vars=runtime_env,
        )
    else:
        print(f"⏳ 正在建立全新 Vertex AI Agent Engine：{display_name} ...")
        remote_app = agent_engines.create(
            agent_engine=app_to_deploy,
            display_name=display_name,
            requirements=runtime_requirements,
            extra_packages=REQUIRED_EXTRA_PACKAGES,
            env_vars=runtime_env,
        )

    print("=" * 72)
    print(" ✅ Vertex AI Agent Engine 部署成功！")
    print(f" 🔗 Resource Name : {remote_app.resource_name}")
    print(" 💡 後續更新同一實例時，可將上方 Resource Name 填入 adk_km_agent/.env 之 AGENT_ENGINE_ID。")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

