"""配置与数据目录管理。

数据目录（存放 tasks.json / settings.json）解析优先级：
1. 命令行 --data-dir <路径>
2. 环境变量 DOWNLOADS_TOOL_DATA
3. 指针文件（上次通过 1/2/UI 设置过的自定义位置）
4. 默认 ~/.downloads_tool
"""
import argparse
import json
import logging
import logging.handlers
import os
import shutil
import sys
import threading

logger = logging.getLogger("downloader")

DEFAULT_DATA_DIR = os.path.join(os.path.expanduser("~"), ".downloads_tool")
POINTER_FILE = os.path.join(DEFAULT_DATA_DIR, "pointer.json")
ENV_KEY = "DOWNLOADS_TOOL_DATA"

DEFAULT_SETTINGS = {
    "save_dir": os.path.join(os.path.expanduser("~"), "Downloads"),
    "thread_count": 8,
    "speed_limit": 0,
    "auto_open": False,
    # 在线更新（GitHub 发行版）：上次检查时间 / 已跳过的版本 / 永久忽略更新提示
    "last_update_check": 0.0,
    "skipped_update_version": "",
    "update_ignored": False,
}

DATA_DIR = DEFAULT_DATA_DIR
STATE_FILE = os.path.join(DATA_DIR, "tasks.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")


def apply_data_dir(path: str, remember: bool = True, migrate: bool = False):
    """切换数据目录；remember=True 时写指针文件，后续启动自动沿用。

    migrate=True 且新目录尚无 tasks.json 时，把旧目录的 tasks.json/settings.json
    **复制**到新目录——只复制不删除原文件，旧文件保留作备份，避免误删用户真实配置。
    默认 migrate=False：测试与临时切换绝不碰源目录文件。
    """
    global DATA_DIR, STATE_FILE, SETTINGS_FILE
    path = os.path.abspath(os.path.expanduser(path))
    os.makedirs(path, exist_ok=True)
    old = DATA_DIR
    DATA_DIR = path
    STATE_FILE = os.path.join(path, "tasks.json")
    SETTINGS_FILE = os.path.join(path, "settings.json")
    if remember and os.path.normcase(path) != os.path.normcase(DEFAULT_DATA_DIR):
        os.makedirs(DEFAULT_DATA_DIR, exist_ok=True)
        _write_json(POINTER_FILE, {"data_dir": path})
    elif remember and os.path.normcase(path) == os.path.normcase(DEFAULT_DATA_DIR) \
            and os.path.isfile(POINTER_FILE):
        os.remove(POINTER_FILE)
    if migrate and os.path.normcase(old) != os.path.normcase(path) \
            and os.path.isfile(os.path.join(old, "tasks.json")) \
            and not os.path.exists(STATE_FILE):
        for name in ("tasks.json", "settings.json"):
            src = os.path.join(old, name)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(path, name))


def init(argv=None):
    """解析命令行/环境变量/指针文件，确定数据目录"""
    parser = argparse.ArgumentParser(prog="downloader", add_help=True,
                                     description="多线程下载工具（Python 版）")
    parser.add_argument("--data-dir", help="自定义配置/任务数据保存目录")
    args, _ = parser.parse_known_args(argv)

    chosen = args.data_dir or os.environ.get(ENV_KEY)
    if not chosen and os.path.isfile(POINTER_FILE):
        try:
            with open(POINTER_FILE, encoding="utf-8") as f:
                chosen = json.load(f).get("data_dir")
        except (OSError, json.JSONDecodeError):
            chosen = None
    if chosen:
        apply_data_dir(chosen, remember=True)


def _write_json(path: str, data):
    """原子写。与 manager.save_state 可能并发，临时文件名带 pid 以免互相覆盖。"""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def load_settings() -> dict:
    settings = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            settings.update(json.load(f))
    except (OSError, json.JSONDecodeError):
        pass
    return settings


def save_settings(settings: dict):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        _write_json(SETTINGS_FILE, settings)
    except OSError as e:
        # 静默吞掉会让用户以为设置已保存，重启后才发现没生效
        logger.warning("保存设置失败: %s", e)


_LOG_HANDLER = None


def log_file_path() -> str:
    return os.path.join(DATA_DIR, "logs", "app.log")


def setup_logging():
    """配置滚动文件日志与未捕获异常钩子。

    打包版 console=False 没有 stderr，此前 logger.warning/exception 全部落空；
    日志统一写到 <数据目录>/logs/app.log（2MB × 3 个备份）。切换数据目录后
    重复调用会把 Handler 平滑迁移到新目录，不会重复挂 Handler。
    """
    global _LOG_HANDLER
    path = log_file_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    root = logging.getLogger("downloader")
    root.setLevel(logging.INFO)
    if _LOG_HANDLER is not None and _LOG_HANDLER.baseFilename == path:
        return _LOG_HANDLER
    if _LOG_HANDLER is not None:
        root.removeHandler(_LOG_HANDLER)
        try:
            _LOG_HANDLER.close()
        except Exception:
            pass
        _LOG_HANDLER = None
    handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s"))
    root.addHandler(handler)
    root.propagate = False
    _LOG_HANDLER = handler

    def _sys_hook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        logger.critical("未捕获异常导致程序异常退出", exc_info=(exc_type, exc, tb))

    def _thread_hook(args):
        if args.exc_type is SystemExit:
            return
        logger.error("线程 %s 抛出未捕获异常", args.thread.name if args.thread else "?",
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook
    logger.info("日志初始化完成: %s", path)
    return handler
