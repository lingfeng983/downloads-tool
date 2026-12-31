"""在线更新：从 GitHub 发行版检查新版本、下载新版 exe、替换自身并重启。

版本源：https://api.github.com/repos/<owner>/<repo>/releases（公开接口，无需令牌）。
tag 约定 vN / vN.N / vN.N.N，取其数字段做语义化比较；比较时把本机 __version__
末尾的 .0 视作 2 段（"2.0.0" 对应标签 v2.0），避免等于最新 tag 的已发布包
被误报为可更新。
"""
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
from typing import Any

from PyQt5.QtCore import QObject, pyqtSignal

logger = logging.getLogger("downloader")

OWNER = "lingfeng983"
REPO = "downloads-tool"
API = "https://api.github.com"
RELEASE_PAGE = f"https://github.com/{OWNER}/{REPO}/releases"
CHECK_INTERVAL = 24 * 3600        # 自动检查的最小间隔（秒）
DOWNLOAD_CEILING = 200 * 1024 * 1024   # 内容长度上限，防异常响应写满磁盘
APP_ID = "{B7E4A2C1-9F3D-4E58-8C26-D1A0F5B97E43}_is1"
INSTALLED_MARKER = "installed.ini"

UA = "Mozilla/5.0 (compatible; DownloadsTool-Updater)"


def version_tuple(tag: str) -> tuple:
    return tuple(int(p) for p in re.findall(r"\d+", str(tag or "")))


def _release_score(rel: dict) -> tuple:
    return (version_tuple(rel.get("tag_name", "")),
            str(rel.get("created_at", "")), int(rel.get("id") or 0))


def pick_latest(releases: list) -> dict:
    """选出版本号最大且带便携版 exe 附件的正式发行版"""
    candidates = [r for r in releases
                  if not r.get("prerelease") and not r.get("draft")
                  and any(str(a.get("name", "")).lower().endswith(".exe")
                          and not _is_installer_asset(a.get("name", ""))
                          for a in (r.get("assets") or []))]
    return max(candidates, key=_release_score) if candidates else {}


def _is_installer_asset(name: str) -> bool:
    """安装包附件命名特征：自动更新只认免安装单文件，装包由用户手动下载"""
    n = str(name).lower()
    return "安装包" in n or "setup" in n or "install" in n


def exe_asset(rel: dict) -> dict:
    """选便携版 exe 附件；发行版同时上传安装包时跳过安装包附件"""
    assets = [a for a in (rel.get("assets") or [])
              if str(a.get("name", "")).lower().endswith(".exe")]
    portable = [a for a in assets if not _is_installer_asset(a.get("name", ""))]
    pool = portable or assets
    return pool[0] if pool else {}


def installer_asset(rel: dict) -> dict:
    """选 Inno 安装包附件（没有则返回空 dict）"""
    for a in (rel.get("assets") or []):
        n = str(a.get("name", ""))
        if n.lower().endswith(".exe") and _is_installer_asset(n):
            return a
    return {}


def parse_release_tag(tag: str) -> str:
    """v3 -> 3；解析不出数字返回空串"""
    return ".".join(str(p) for p in version_tuple(tag))


def is_newer(latest: str, current: str) -> bool:
    """语义化比较，缺段补 0；latest 为空表示无可用版本"""
    if not latest or not current:
        return False
    lp = [int(p) for p in latest.split(".") if p.isdigit()]
    cp = [int(p) for p in current.split(".") if p.isdigit()]
    if len(cp) == 3 and cp[2] == 0:
        cp = cp[:2]
    n = max(len(lp), len(cp))
    lp += [0] * (n - len(lp))
    cp += [0] * (n - len(cp))
    return lp > cp


def _request_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_update(local_version: str) -> dict:
    """返回 {"ok": bool, "available": bool, ...}；网络失败 ok=False"""
    # 无论处于哪个分支，都把"当前本地版本号"带进结果，供 UI 一并展示
    # （"已是最新版本（v3.3.1）"需显示当前版本，之前漏回导致版本号空白）
    _base = {"local_version": local_version}
    url = f"{API}/repos/{OWNER}/{REPO}/releases?per_page=100"
    try:
        releases = _request_json(url)
        if isinstance(releases, dict):      # 个别接口只返回单个对象
            releases = [releases]
        rel = pick_latest(releases)
    except Exception as e:
        logger.warning("检查更新失败: %s", e)
        return {**_base, "ok": False,
                "error": f"无法连接 GitHub 获取最新版本（{e}）"}
    if not rel:
        return {**_base, "ok": True, "available": False}
    latest = parse_release_tag(rel.get("tag_name", ""))
    if not is_newer(latest, local_version):
        return {**_base, "ok": True, "available": False}
    html = rel.get("html_url") or f"{RELEASE_PAGE}/tag/{rel.get('tag_name', '')}"
    asset = exe_asset(rel)
    name = asset.get("name") or "新版本.exe"
    dl = asset.get("browser_download_url") or _asset_fallback_url(rel, name)
    iasset = installer_asset(rel)
    iname = iasset.get("name") or ""
    idl = (iasset.get("browser_download_url") or _asset_fallback_url(rel, iname)) \
        if iname else ""
    body = rel.get("body") or ""
    return {
        **_base,
        "ok": True,
        "available": True,
        "tag": rel.get("tag_name", ""),
        "version": latest,
        "title": rel.get("name") or rel.get("tag_name", ""),
        "body": body[:4000],
        "page_url": html,
        "file_name": name,
        "download_url": dl,
        "sha256": _extract_portable_sha256(body),
        "installer_file_name": iname,
        "installer_download_url": idl,
        "installer_sha256": _extract_installer_sha256(body),
    }


def _extract_portable_sha256(body: str) -> str:
    """从发行版正文提取免安装版 exe 的 SHA256。

    兼容两种正文格式：
    - Gitee 旧格式单行 "SHA256: <64hex>"（只有便携版校验值）
    - GitHub 新格式两行 "SHA256（免安装版）: …" / "SHA256（安装包版）: …"
    自动更新只下载免安装版，拿错行必然校验失败。
    """
    first = ""
    for line in (body or "").splitlines():
        low = line.lower()
        if "sha256" not in low:
            continue
        m = re.search(r"[0-9a-fA-F]{64}", line)
        if not m:
            continue
        if "免安装" in line or "portable" in low:
            return m.group(0).lower()
        if "安装包" in line or "setup" in low or "install" in low:
            continue      # 安装包的校验值不是自动更新要的
        if not first:
            first = m.group(0).lower()
    return first


def _extract_installer_sha256(body: str) -> str:
    for line in (body or "").splitlines():
        low = line.lower()
        if "sha256" not in low:
            continue
        if "免安装" in line or "portable" in low:
            continue
        m = re.search(r"[0-9a-fA-F]{64}", line)
        if m and ("安装包" in line or "setup" in low or "install" in low):
            return m.group(0).lower()
    return ""


def is_installer_managed(target_exe: str | None = None) -> bool:
    """判断当前 exe 是否由 Inno 安装器管理（位于安装目录且带安装标记/注册表项）。

    安装到 Program Files 的版本不能靠普通权限原地 copy 覆盖成"便携单文件"，
    必须下载 Inno 安装包走安装器升级。
    """
    target = os.path.abspath(target_exe or sys.executable)
    app_dir = os.path.normcase(os.path.normpath(os.path.dirname(target)))
    if os.path.isfile(os.path.join(app_dir, INSTALLED_MARKER)):
        return True
    if sys.platform == "win32":
        try:
            import winreg
        except ImportError:
            return False
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall" + "\\" + APP_ID
                try:
                    with winreg.OpenKey(hive, key_path, 0,
                                        winreg.KEY_READ | view) as k:
                        for value_name in ("InstallLocation", "Inno Setup: App Path"):
                            try:
                                loc = winreg.QueryValueEx(k, value_name)[0]
                            except OSError:
                                continue
                            if loc and os.path.normcase(
                                    os.path.normpath(str(loc).rstrip("\\/"))) == app_dir:
                                return True
                except OSError:
                    continue
    return False


def select_update_package(info: dict) -> tuple[str, str, str, bool]:
    """按当前安装方式选择 (下载地址, 文件名, SHA256, 是否安装包)"""
    if info.get("installer_download_url") and is_installer_managed():
        return (info["installer_download_url"],
                info.get("installer_file_name") or "安装包.exe",
                info.get("installer_sha256") or "", True)
    return (info.get("download_url") or "",
            info.get("file_name") or "update.exe",
            info.get("sha256") or "", False)


def _asset_fallback_url(rel: dict, name: str) -> str:
    """GitHub 附件直链有固定形态：/releases/download/<tag>/<urlencoded 文件名>"""
    return (f"https://github.com/{OWNER}/{REPO}/releases/download/"
            f"{urllib.parse.quote(str(rel.get('tag_name', '')))}/"
            f"{urllib.parse.quote(name)}")


def is_frozen_exe() -> bool:
    return bool(getattr(sys, "frozen", False)) and sys.platform == "win32"


def _run_detached(cmd: list):
    kwargs: dict[str, Any]
    if sys.platform == "win32":
        # 不能用 DETACHED_PROCESS / CREATE_NO_WINDOW：cmd 处于「无控制台」状态时，
        # 批处理里每次拉起 ping.exe 等外部命令，Windows 都会给它单独新建一个可见
        # 终端窗口（Win11 默认终端为 Windows Terminal 时，每次重试都弹一个
        # 「ping 127.0.0.1」窗口，用户看到屏幕一直被刷新）。
        # 正确做法：CREATE_NEW_CONSOLE 给 cmd 独立控制台 + STARTF_USESHOWWINDOW/SW_HIDE
        # 把它藏起来——子进程直接继承这个隐藏控制台，不再新建任何可见窗口；
        # CREATE_NEW_PROCESS_GROUP 隔离 Ctrl 事件，旧进程退出不影响替换脚本继续运行。
        CREATE_NEW_CONSOLE = 0x00000010
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        kwargs = {"creationflags": (CREATE_NEW_CONSOLE | CREATE_NEW_PROCESS_GROUP),
                  "startupinfo": si,
                  "close_fds": True}
    else:
        kwargs = {"start_new_session": True, "close_fds": True}
    subprocess.Popen(cmd, **kwargs)


def update_status_file() -> str:
    from . import config
    return os.path.join(config.DATA_DIR, "update_result.txt")


def _bat_escape(path: str) -> str:
    """batch 脚本内未开启延迟扩展时只需转义 %（! 原样安全）"""
    return str(path).replace("%", "%%")


def write_restart_script(new_exe: str, target_exe: str, max_tries: int = 20,
                         status_file: str | None = None,
                         restart: bool = True) -> str:
    """生成替换脚本：覆盖旧 exe 成功并核对大小后才删新包、重启新版。

    失败保护（旧版退出但未能替换时绝不静默丢更新）：
    - 用 ping 而非反复拉起 PowerShell 做间隔等待（秒级且不卡 24 秒）；
      ping 必须经由 _run_detached 的「隐藏独立控制台」运行，子进程继承该控制台才不弹窗；
    - 只有 `target_exe.new` 也写入成功且大小一致才允许删除新包，否则完整保留新包；
    - 把结果写入状态文件（下次启动弹窗告知用户），并按需重启旧版程序。
    """
    if status_file is None:
        status_file = update_status_file()
    os.makedirs(os.path.dirname(os.path.abspath(status_file)), exist_ok=True)
    script = os.path.join(os.path.dirname(new_exe) or ".", "_update_restart.bat")
    max_tries = max(1, int(max_tries))
    n = _bat_escape(new_exe)
    t = _bat_escape(target_exe)
    s = _bat_escape(status_file)
    lines = [
        "@echo off",
        "setlocal",
        f'for %%A in ("{n}") do set "nsize=%%~zA"',
        "set /a tries=0",
        ":replace",
        f'copy /y "{n}" "{t}" >nul 2>nul',
        "if errorlevel 1 goto next_try",
        f'for %%B in ("{t}") do set "tsize=%%~zB"',
        'if not "%nsize%"=="%tsize%" goto next_try',
        "goto done",
        ":next_try",
        "set /a tries+=1",
        f"if %tries% lss {max_tries} (",
        "    ping -n 2 127.0.0.1 >nul 2>nul",
        "    goto replace",
        ")",
        "rem ---- 覆盖失败：先尝试 .new 兜底，仅成功后才删新包 ----",
        f'copy /y "{n}" "{t}.new" >nul 2>nul',
        "if errorlevel 1 goto fallback_failed",
        f'for %%C in ("{t}.new") do set "csize=%%~zC"',
        'if not "%nsize%"=="%csize%" goto fallback_failed',
        f'del "{n}" >nul 2>nul',
        "goto write_fail",
        ":fallback_failed",
        f'if exist "{t}.new" del "{t}.new" >nul 2>nul',
        ":write_fail",
    ]
    msg = (f"上次更新未能自动替换程序文件，新版安装包已保留在：{new_exe}。"
           "请手动运行或改名覆盖后重试。")
    lines.extend([
        f'if exist "{s}" del "{s}" >nul 2>nul',
        f'echo FAIL>"{s}"',
        f'echo {_bat_escape(msg)}>>"{s}"',
    ])
    if restart:
        lines.append(f'start "" "{t}"')
    # 不在脚本内部自删自身（Windows 下 cmd 持有批处理句柄时自删会报占用并把
    # 退出码覆盖成 1）；脚本留在更新缓存目录复用，体量约 1KB。
    lines.extend([
        "exit /b 2",
        ":done",
        f'if exist "{s}" del "{s}" >nul 2>nul',
        f'del "{n}" >nul 2>nul',
    ])
    if restart:
        lines.append(f'start "" "{t}"')
    lines.extend([
        "exit /b 0",
        "",
    ])
    body = "\r\n".join(lines)
    # 二进制写入纯 CRLF：文本模式在 Windows 会把 \n 再转成 \r\n 形成 \r\r\n，
    # cmd.exe 遇到多余回车会解析错乱。
    for enc in ("mbcs", "gbk"):
        try:
            with open(script, "wb") as f:
                f.write(body.encode(enc, errors="replace"))
            break
        except (LookupError, OSError):
            continue
    return script


def read_update_feedback() -> tuple[str, str] | None:
    """读取上次更新回执（若有），读后删除状态文件。返回 (OK/FAIL, 消息)"""
    path = update_status_file()
    try:
        with open(path, encoding="mbcs", errors="replace") as f:
            lines = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
    except OSError:
        return None
    _silent_remove(path)
    if not lines:
        return None
    code = lines[0].upper()
    msg = "\n".join(lines[1:]) if len(lines) > 1 else ""
    return code, msg


def apply_update(new_exe: str, info: dict, parent=None):
    """下载完成后的落地动作：
    - 安装器管理的安装版：调起 Inno 安装包（走 UAC 提权覆盖安装）；
    - 便携版：生成替换脚本后台替换并重启；
    - 非打包运行返回 None，由调用方打开所在目录。
    返回值非空字符串表示已发起后台/安装器动作，调用方应退出当前程序。
    """
    if not new_exe or not os.path.isfile(new_exe):
        return None
    if not is_frozen_exe():
        return None
    target = sys.executable
    if is_installer_managed(target) or _is_installer_asset(os.path.basename(new_exe)):
        # 通过 ShellExecute 调起安装包，让安装器自身 manifest 触发 UAC 提权；
        # 安装器带 CloseApplications=yes 会先关闭本程序再覆盖，装完自动运行新版。
        os.startfile(new_exe, "/NORESTART /CLOSEAPPLICATIONS")
        return "installer"
    script = write_restart_script(new_exe, target)
    _run_detached(["cmd.exe", "/c", script])
    return script


def _silent_remove(path: str):
    try:
        os.remove(path)
    except OSError:
        pass


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(blk)
    return h.hexdigest()


class UpdateWorker(QObject):
    """检查与下载都在后台线程执行，信号回主线程"""
    checked = pyqtSignal(dict)
    download_progress = pyqtSignal(int, int)       # 已下载字节, 总字节（未知为 -1）
    download_done = pyqtSignal(str)                # 落盘路径
    download_failed = pyqtSignal(str)

    def __init__(self, local_version: str = ""):
        super().__init__()
        if not local_version:
            from . import __version__ as local_version
        self.local_version = local_version
        self._cancel = False
        self._expected_sha256 = ""
        self._require_sha256 = True
        self._thread: threading.Thread | None = None
        self._resp = None
        self._resp_lock = threading.Lock()

    def check(self):
        self._spawn("update-check", lambda: self._do_check())

    def start_download(self, url: str, file_name: str, expected_sha256: str = "",
                       require_sha256: bool = True):
        """下载更新包。默认要求发行版必须提供 SHA256 并校验通过，拒绝静默替换未校验文件。"""
        self._cancel = False
        self._expected_sha256 = (expected_sha256 or "").strip().lower()
        self._require_sha256 = bool(require_sha256)
        self._spawn("update-download", lambda: self._do_download(url, file_name))

    def cancel_download(self):
        self._cancel = True
        with self._resp_lock:
            resp = self._resp
        if resp is not None:
            def _close():
                try:
                    resp.close()
                except Exception:
                    pass
            threading.Thread(target=_close, daemon=True,
                             name="update-cancel").start()

    def _spawn(self, name: str, fn):
        def run():
            try:
                fn()
            except Exception as e:      # 兜底：线程内异常不能静默丢失
                logger.warning("%s 线程异常: %s", name, e)
                self.download_failed.emit(str(e))
        self._thread = threading.Thread(target=run, daemon=True, name=name)
        self._thread.start()

    def _do_check(self):
        # local_version 已由 fetch_update 在所有分支统一注入，无需在此重复赋值
        self.checked.emit(fetch_update(self.local_version))

    def _download_dir(self) -> str:
        from . import config
        path = os.path.join(config.DATA_DIR, "update")
        os.makedirs(path, exist_ok=True)
        return path

    def _do_download(self, url: str, file_name: str):
        safe = os.path.basename(file_name) or "update.exe"
        dest = os.path.join(self._download_dir(), safe)
        tmp = dest + ".part"
        try:
            if self._require_sha256 and len(self._expected_sha256) != 64:
                raise ValueError(
                    "发行版未提供有效的 SHA256 校验值，为确保程序安全已拒绝自动更新；"
                    "请通过「查看发布页」手动下载核对")
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as resp:
                with self._resp_lock:
                    self._resp = resp
                try:
                    with open(tmp, "wb") as out:
                        total = int(resp.headers.get("Content-Length") or 0)
                        if total > DOWNLOAD_CEILING:
                            raise ValueError(f"响应体积异常（{total} 字节），已中止")
                        done = 0
                        while True:
                            if self._cancel:
                                raise InterruptedError("已取消下载")
                            chunk = resp.read(32768)
                            if self._cancel:
                                raise InterruptedError("已取消下载")
                            if not chunk:
                                break
                            out.write(chunk)
                            done += len(chunk)
                            if done > DOWNLOAD_CEILING:
                                raise ValueError("下载体积超出预期，已中止")
                            self.download_progress.emit(done, total or -1)
                finally:
                    with self._resp_lock:
                        self._resp = None
            os.replace(tmp, dest)
            if self._expected_sha256:
                digest = _file_sha256(dest)
                if digest != self._expected_sha256:
                    _silent_remove(dest)
                    raise ValueError(
                        f"安装包校验失败（SHA256 不匹配），已删除下载文件。"
                        f"期望 {self._expected_sha256[:16]}…，实际 {digest[:16]}…")
            if self._cancel:
                raise InterruptedError("已取消下载")
            self.download_done.emit(dest)
        except Exception as e:
            _silent_remove(tmp)
            logger.warning("更新下载失败: %s", e)
            if isinstance(e, InterruptedError) or self._cancel:
                self.download_failed.emit("下载失败：已取消下载")
            else:
                self.download_failed.emit(f"下载失败：{e}")
