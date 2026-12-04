"""命令行入口 v2：支持单实例自动接替、常驻桌面控制台模式、标准 MCP Server 模式与诊断子命令。"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

import psutil

from .config import DATA, LOG_DIR, load
from .engine import TwinEngine
from .panel import PanelServer
from .store import Store
from .style import extract_from_wechat_db
from .transport import WeChatTransport

PID_FILE = DATA / "twin.pid"


def setup_logging(quiet_stdout: bool = False) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / f"twin_{time.strftime('%Y%m%d')}.log"
    handlers: list[logging.Handler] = [logging.FileHandler(log_file, encoding="utf-8")]
    if not quiet_stdout:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def stop_existing_daemon() -> bool:
    """若已有旧的 twin run 实例占用端口，先干净终止它，避免双实例冲突。"""
    my_pid = os.getpid()
    killed = False
    if PID_FILE.exists():
        try:
            old_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            if old_pid != my_pid and psutil.pid_exists(old_pid):
                p = psutil.Process(old_pid)
                if "python" in (p.name() or "").lower():
                    p.terminate()
                    p.wait(timeout=3)
                    killed = True
        except Exception:
            pass
    return killed


def main(argv: list[str] | None = None) -> int:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(prog="twin", description="Twin · 微信分身与沟通博弈系统")
    sub = parser.add_subparsers(dest="cmd")

    p_run = sub.add_parser("run", help="启动常驻服务 + 桌面控制台应用（默认）")
    p_run.add_argument("--no-window", action="store_true", help="仅后台监听端口，不自动弹出桌面窗口")

    sub.add_parser("mcp", help="以标准 stdio MCP Server 模式启动，供外部 Agent 接入")
    sub.add_parser("stop", help="停止正在后台运行的 Twin 守护进程")
    sub.add_parser("doctor", help="检查微信连接、本地 BGE 向量库与本人说话风格")
    sub.add_parser("status", help="输出当前运行统计与客户画像摘要")

    args = parser.parse_args(argv)
    cmd = args.cmd or "run"

    if cmd == "mcp":
        setup_logging(quiet_stdout=True)
        from .mcp_server import run_stdio_server
        return run_stdio_server()

    setup_logging(quiet_stdout=False)

    if cmd == "stop":
        stopped = stop_existing_daemon()
        print("已停止后台进程" if stopped else "当前没有运行中的后台进程")
        return 0

    cfg = load()
    store = Store()

    if cmd == "status":
        print(json.dumps({
            "auto_enabled": store.auto_enabled,
            "exit_on_window_close": store.exit_on_window_close,
            "metrics": store.get_metrics(),
            "contacts": store.get_advisor_overview(),
            "open_alerts": store.list_alerts("open"),
        }, ensure_ascii=False, indent=2))
        return 0

    transport = WeChatTransport(cfg)

    if cmd == "doctor":
        style = extract_from_wechat_db(transport.db)
        engine = TwinEngine(cfg, store, transport)
        engine.sync_whitelist(catchup_unanswered=False)
        awake = transport.ensure_wechat_awake()
        print(json.dumps({
            "self_wxid": transport.self_wxid,
            "self_nickname": transport.self_nickname,
            "wechat_window_ready": awake,
            "kb_backend": engine.kb.backend,
            "llm_pool": store.llm_pool_summary(),
            "extracted_style": style,
            "contacts": store.get_advisor_overview(),
            "metrics": store.get_metrics(),
        }, ensure_ascii=False, indent=2))
        return 0

    # run 模式：自动接替旧实例 + 写 PID 文件
    stop_existing_daemon()
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

    engine = TwinEngine(cfg, store, transport)
    engine.sync_whitelist(catchup_unanswered=False)
    engine.boot_probe_untested_async()

    done_evt = False

    def _clean_exit():
        nonlocal done_evt
        done_evt = True
        engine.stop()
        try:
            PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        os._exit(0)

    panel = PanelServer(engine, on_shutdown=_clean_exit)
    url = panel.start(open_app_window=not getattr(args, "no_window", False))
    engine.start_background()
    print(f"Twin 已启动！控制台地址：{url}", flush=True)
    try:
        while not done_evt:
            time.sleep(1.0)
    except KeyboardInterrupt:
        engine.stop()
        panel.stop()
        PID_FILE.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
