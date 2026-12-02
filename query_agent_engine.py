# -*- coding: utf-8 -*-
"""
GovProAI V2.0 — Google Vertex AI Agent Engine 互動式測試與公文查詢 CLI 腳本
功能：
  1. 自動讀取 adk_km_agent/.env 的 GOOGLE_CLOUD_PROJECT、GOOGLE_CLOUD_LOCATION 與 AGENT_ENGINE_ID。
  2. 支援「互動式多輪對話模式（維持同一個雲端 Session）」與「單次指令／檔案查詢模式」。
  3. 完整印出每個子代理（CaseParserAgent ➔ ErroneousPatternMatcherAgent ➔ GovernanceReviewerAgent）
     的即時工具呼叫軌跡、耗時與最終防弊分析回覆。

使用範例：
  # 1. 離線檢核連線設定（不呼叫 GCP）
  python query_agent_engine.py --check

  # 2. 啟動互動式多輪對話（推薦）
  python query_agent_engine.py

  # 3. 單次執行內建 5,200 萬元工程申訴案範例測試
  python query_agent_engine.py --sample

  # 4. 單次傳送自訂案情文字
  python query_agent_engine.py --message "請查詢目前機關高頻缺失熱點 TOP 排行"

  # 5. 直接讀取本機 PDF / DOCX / ODT / TXT 公文檔並送雲端代理分析
  python query_agent_engine.py --file ./sample_report.pdf
"""

from pathlib import Path
from typing import Any, Dict
import argparse
import sys

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from backend.remote_agent_client import (
    DEFAULT_ENV_FILE,
    get_remote_agent_status,
    query_remote_agent_engine,
)

SAMPLE_APPEAL_PROMPT = (
    "請執行完整三代理分析（先產出結構化解析、277 項錯誤行為態樣比對與防弊摘要，等待 HITL 確認、暫不寫入資料庫）：\n"
    "【採購申訴審議判斷書】案號：訴1150012號，招標機關：某工程處，採購預算 5,200 萬元。\n"
    "主旨：押標金不予發還與投標廠商資格認定爭議。\n"
    "說明：招標文件非屬特殊或巨額採購卻限定投標廠商須取得 ISO 9001 驗證並於投標時檢附原廠授權代理證明書，"
    "且指定特定廠牌未加註同等品字樣，另未依採購法第58條程序即於招標文件規定未繳交差額保證金者押標金不予發還。"
    "申訴會認定違反採購法第26條、第36條、第37條及第58條，原異議處理結果撤銷，申訴有理由。"
)

HOTSPOTS_PROMPT = "請呼叫 get_km_hotspots_tool 查詢本機關目前累計高頻命中的政府採購錯誤行為態樣 TOP 排行，並條列防弊建議。"


def print_status_banner(status: Dict[str, Any], session_id: str = "") -> None:
    print("=" * 74)
    print(" ☁️  GovProAI V2.0 — Vertex AI Agent Engine 雲端多代理測試控制台")
    print("=" * 74)
    print(f" • Env 設定檔     : {DEFAULT_ENV_FILE} ({'已載入' if status['env_file_exists'] else '不存在'})")
    print(f" • GCP Project    : {status['project'] or '(尚未設定)'}")
    print(f" • GCP Location   : {status['location']}")
    print(f" • Agent Engine   : {status['agent_engine_id'] or '(尚未設定 AGENT_ENGINE_ID)'}")
    print(f" • Vertex AI SDK  : {status['aiplatform_version'] or '未安裝'}")
    print(f" • ADK SDK        : {status['adk_version'] or '未安裝'}")
    if session_id:
        print(f" • 當前 Session   : {session_id}")
    if status.get("console_url"):
        print(f" • Cloud Console  : {status['console_url']}")
    print("=" * 74)


def print_query_result(result: Dict[str, Any]) -> None:
    print("\n" + "-" * 74)
    print(
        f" ⚡ 雲端多代理執行完成｜耗時：{result['latency_ms']} ms｜"
        f"Session：{result['session_id']}"
    )
    print("-" * 74)
    print(" 🕸️  多代理執行軌跡（Agent Events）：")
    for ev in result.get("events") or []:
        author = ev.get("author", "agent")
        calls = ev.get("tool_calls") or []
        resps = ev.get("tool_responses") or []
        summary_bits = []
        if calls:
            summary_bits.append("呼叫工具: " + ", ".join(calls))
        if resps:
            summary_bits.append("工具回傳: " + ", ".join(resps))
        if ev.get("text"):
            preview = ev["text"].replace("\n", " ")[:90]
            summary_bits.append(f"輸出: {preview}{'…' if len(ev['text']) > 90 else ''}")
        detail = " ｜ ".join(summary_bits) if summary_bits else "狀態交棒"
        print(f"   [{ev.get('step')}] {author} ➔ {detail}")

    print("\n 💬 雲端 Agent Engine 最終回覆：")
    print("-" * 74)
    print(result.get("final_response", ""))
    print("-" * 74 + "\n")


def load_prompt_from_file(file_path: Path) -> str:
    if not file_path.exists():
        raise FileNotFoundError(f"找不到指定的檔案：{file_path}")
    file_bytes = file_path.read_bytes()
    from backend.document_parser import extract_document_text

    parsed = extract_document_text(file_bytes, file_path.name)
    text = (parsed.get("text") or "").strip()
    if not text:
        raise ValueError(f"無法自檔案 {file_path.name} 擷取可用文字內容。")
    return (
        f"以下為機關上傳之公文／報告檔案（檔名：{file_path.name}，共 {parsed.get('page_count', 1)} 頁），"
        f"請執行 CaseParserAgent ➔ ErroneousPatternMatcherAgent ➔ GovernanceReviewerAgent 完整解析與 277 項錯誤行為態樣比對"
        f"（先產出 HITL 預覽，待人工確認後再寫入）：\n\n{text[:8000]}"
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="互動式或單次測試已部署於 Google Vertex AI Agent Engine 的 GovProAI 多代理系統。"
    )
    parser.add_argument("--env-file", default=str(DEFAULT_ENV_FILE), help="指定 .env 路徑")
    parser.add_argument("--project", default="", help="覆寫 GOOGLE_CLOUD_PROJECT")
    parser.add_argument("--location", default="", help="覆寫 GOOGLE_CLOUD_LOCATION")
    parser.add_argument("--agent-engine-id", default="", help="覆寫 AGENT_ENGINE_ID")
    parser.add_argument("--user-id", default="govpro-cli-auditor", help="使用者識別碼")
    parser.add_argument("--session-id", default="", help="續用既有雲端 Session ID")
    parser.add_argument("--message", "-m", default="", help="單次查詢訊息")
    parser.add_argument("--file", "-f", default="", help="讀取本機 PDF/DOCX/ODT/TXT 檔並送雲端代理分析")
    parser.add_argument("--sample", action="store_true", help="單次送出內建 5,200 萬工程申訴案範例測試")
    parser.add_argument("--hotspots", action="store_true", help="單次查詢機關高頻錯誤行為態樣熱點")
    parser.add_argument("--check", action="store_true", help="僅離線檢核環境與 AGENT_ENGINE_ID 設定，不呼叫 GCP")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    env_path = Path(args.env_file)
    status = get_remote_agent_status(env_path=env_path)

    if args.project:
        status["project"] = args.project
    if args.location:
        status["location"] = args.location
    if args.agent_engine_id:
        status["agent_engine_id"] = args.agent_engine_id

    print_status_banner(status, session_id=args.session_id)

    if args.check:
        if status["project"] and status["agent_engine_id"] and status["sdk_installed"]:
            print("[OK] 雲端 Agent Engine 連線設定完整，可直接執行互動測試或單次查詢。")
            return 0
        print("[WARN] 尚有缺漏設定或套件，請確認 adk_km_agent/.env 與 google-cloud-aiplatform。")
        return 1

    # 單次執行模式（--message / --file / --sample / --hotspots）
    single_prompt = ""
    if args.file:
        single_prompt = load_prompt_from_file(Path(args.file))
    elif args.message:
        single_prompt = args.message
    elif args.sample:
        single_prompt = SAMPLE_APPEAL_PROMPT
    elif args.hotspots:
        single_prompt = HOTSPOTS_PROMPT

    if single_prompt:
        print("⏳ 正在呼叫 Vertex AI Agent Engine 雲端多代理管線，請稍候...")
        res = query_remote_agent_engine(
            message=single_prompt,
            user_id=args.user_id,
            session_id=args.session_id,
            project=args.project,
            location=args.location,
            agent_engine_id=args.agent_engine_id,
            env_path=env_path,
        )
        print_query_result(res)
        return 0

    # 互動式多輪對話 REPL 模式
    print("💡 互動指令：")
    print("   /sample    ➔ 送出內建 5,200 萬元申訴案範例測試三代理管線")
    print("   /hotspots  ➔ 查詢機關高頻錯誤行為態樣 TOP 排行")
    print("   /new       ➔ 開啟全新雲端對話 Session")
    print("   /info      ➔ 顯示目前雲端連線與 Session 資訊")
    print("   /exit      ➔ 離開測試控制台\n")

    current_session = args.session_id
    while True:
        try:
            user_input = input("稽核人員 > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已離開 GovProAI 雲端代理測試控制台。")
            return 0

        if not user_input:
            continue
        lower = user_input.lower()
        if lower in ("/exit", "/quit", "exit", "quit"):
            print("已離開 GovProAI 雲端代理測試控制台。")
            return 0
        if lower == "/new":
            current_session = ""
            print("🔄 已重設本機 Session 指標，下一則訊息將自動建立新的雲端 Session。\n")
            continue
        if lower == "/info":
            print_status_banner(status, session_id=current_session)
            continue

        prompt_to_send = user_input
        if lower == "/sample":
            prompt_to_send = SAMPLE_APPEAL_PROMPT
            print("📄 已載入內建 5,200 萬工程申訴案範例...")
        elif lower == "/hotspots":
            prompt_to_send = HOTSPOTS_PROMPT

        print("⏳ 雲端 Vertex AI Agent Engine 多代理推理中...")
        try:
            res = query_remote_agent_engine(
                message=prompt_to_send,
                user_id=args.user_id,
                session_id=current_session,
                project=args.project,
                location=args.location,
                agent_engine_id=args.agent_engine_id,
                env_path=env_path,
            )
            current_session = res["session_id"]
            print_query_result(res)
        except Exception as exc:
            print(f"\n❌ 雲端呼叫失敗：{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())

