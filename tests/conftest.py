"""pytest 全局隔离与单例清理。

安全目标：
1. 测试会话期间任何配置/任务列表/指针文件/日志都只写入 pytest tmp 目录，
   绝不读写开发者真实的 ~/.downloads_tool（包括 DEFAULT_DATA_DIR 与 POINTER_FILE）。
2. 每个测试结束后关闭并清理 DownloadManager 单例、其监控线程与任务线程，
   防止 test_ui / test_update / 其它测试之间共享单例任务串台。
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
for p in (ROOT, TESTS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from downloader import config  # noqa: E402
from downloader.manager import DownloadManager  # noqa: E402


def _stop_singleton():
    inst = DownloadManager._instance
    DownloadManager._instance = None
    if inst is not None:
        try:
            inst.shutdown()
        except Exception:
            pass
        for t in list(getattr(inst, "_tasks", {}).values()):
            try:
                t.shutdown()
            except Exception:
                pass


@pytest.fixture(scope="session", autouse=True)
def _session_home_isolation(tmp_path_factory):
    home = tmp_path_factory.mktemp("fake_home")
    old_env = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "DOWNLOADS_TOOL_DATA")}
    os.environ["HOME"] = str(home)
    os.environ["USERPROFILE"] = str(home)
    os.environ["DOWNLOADS_TOOL_DATA"] = str(home / "data")

    saved = {
        "DATA_DIR": config.DATA_DIR,
        "STATE_FILE": config.STATE_FILE,
        "SETTINGS_FILE": config.SETTINGS_FILE,
        "DEFAULT_DATA_DIR": config.DEFAULT_DATA_DIR,
        "POINTER_FILE": config.POINTER_FILE,
        "DEFAULT_SAVE_DIR": config.DEFAULT_SETTINGS["save_dir"],
    }
    config.DATA_DIR = str(home / "data")
    config.STATE_FILE = os.path.join(config.DATA_DIR, "tasks.json")
    config.SETTINGS_FILE = os.path.join(config.DATA_DIR, "settings.json")
    config.DEFAULT_DATA_DIR = str(home / "default_data")
    config.POINTER_FILE = os.path.join(config.DEFAULT_DATA_DIR, "pointer.json")
    config.DEFAULT_SETTINGS["save_dir"] = str(home / "Downloads")
    yield home
    # 会话结束恢复模块级常量与环境变量
    config.DATA_DIR = saved["DATA_DIR"]
    config.STATE_FILE = saved["STATE_FILE"]
    config.SETTINGS_FILE = saved["SETTINGS_FILE"]
    config.DEFAULT_DATA_DIR = saved["DEFAULT_DATA_DIR"]
    config.POINTER_FILE = saved["POINTER_FILE"]
    config.DEFAULT_SETTINGS["save_dir"] = saved["DEFAULT_SAVE_DIR"]
    for k, v in old_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(scope="session")
def qapp():
    """会话级 QApplication：由 pytest fixture 缓存持有引用，防止被 GC 提前析构"""
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _per_test_isolation(tmp_path, monkeypatch):
    _stop_singleton()
    d = tmp_path / "cfg"
    d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DATA_DIR", str(d))
    monkeypatch.setattr(config, "STATE_FILE", str(d / "tasks.json"))
    monkeypatch.setattr(config, "SETTINGS_FILE", str(d / "settings.json"))
    monkeypatch.setenv("DOWNLOADS_TOOL_DATA", str(d))
    yield tmp_path
    _stop_singleton()
    # 关闭本测试可能打开的日志文件句柄（Windows 下防止文件占用残留）
    h = getattr(config, "_LOG_HANDLER", None)
    if h is not None:
        import logging
        try:
            logging.getLogger("downloader").removeHandler(h)
            h.close()
        except Exception:
            pass
        config._LOG_HANDLER = None
