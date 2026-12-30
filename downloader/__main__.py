import atexit
import ctypes
import os
import sys
import time

if sys.platform == "win32":
    from ctypes import wintypes

_MUTEX_HANDLE = None   # 持有互斥体句柄，防止被垃圾回收后提前释放
_MUTEX_NAME = r"Local\DownloadsTool.SingleInstance"
_WINDOW_TITLE = "多线程下载工具"
ERROR_ALREADY_EXISTS = 183


def _close_mutex():
    global _MUTEX_HANDLE
    if _MUTEX_HANDLE and sys.platform == "win32":
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CloseHandle(_MUTEX_HANDLE)
        _MUTEX_HANDLE = None


def _pid_for_window(user32, hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _is_our_process(pid: int) -> bool:
    """校验窗口所属进程确实是本程序的进程，避免只按窗口标题误判同名窗口。

    优先比对进程映像完整路径与 sys.executable（大小写/斜杠归一）；进程路径
    查不到时回退比对可执行文件名（兼容 PyInstaller 与 pythonw 启动）。
    """
    if not pid or sys.platform != "win32":
        return False
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            img = os.path.normcase(os.path.normpath(buf.value))
            exe = os.path.normcase(os.path.normpath(sys.executable))
            if img == exe:
                return True
            base = os.path.basename(img).lower()
            return base in ("多线程下载工具.exe", "python.exe", "pythonw.exe") \
                and os.path.basename(exe).lower() in (
                    base, "python.exe", "pythonw.exe")
        return False
    finally:
        k32.CloseHandle(h)


def _ensure_single_instance() -> bool:
    """单实例守卫：返回 True 表示本进程可以继续启动。
    已有实例在运行时，把它的主窗口恢复并置前，返回 False 让本进程退出。"""
    global _MUTEX_HANDLE
    if sys.platform != "win32":
        return True
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.GetLastError.argtypes = []
    k32.GetLastError.restype = wintypes.DWORD

    _MUTEX_HANDLE = k32.CreateMutexW(None, False, _MUTEX_NAME)
    atexit.register(_close_mutex)
    if k32.GetLastError() != ERROR_ALREADY_EXISTS:
        return True

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    user32.MessageBoxW.restype = ctypes.c_int

    hwnd = 0
    # 对方进程可能正在启动（窗口尚未创建完成），短暂重试而不是立刻弹 MessageBox
    for _ in range(20):
        candidate = user32.FindWindowW(None, _WINDOW_TITLE)
        if candidate and _is_our_process(_pid_for_window(user32, candidate)):
            hwnd = candidate
            break
        time.sleep(0.1)
    if hwnd:
        # 关闭按钮是最小化到托盘（hide），窗口被系统隐藏但仍存在，重新显示即可
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)    # SW_RESTORE：从最小化恢复
        else:
            user32.ShowWindow(hwnd, 8)    # SW_SHOWNA：从托盘隐藏中恢复，不抢焦点
        user32.SetForegroundWindow(hwnd)
    else:
        user32.MessageBoxW(None, "多线程下载工具已在运行，请查看任务栏或系统托盘。",
                           "提示", 0x40)
    return False


def main():
    if not _ensure_single_instance():
        return

    from . import config
    config.init(sys.argv[1:])
    config.setup_logging()

    try:
        # 任务栏分组用独立 AppUserModelID：源码运行时避免任务栏沿用 python.exe
        # 的默认图标；打包 exe 则确保与应用图标一致
        if sys.platform == "win32":
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("DownloadsTool")
            # 高 DPI 感知必须在 QApplication 实例化前声明：否则 Windows 在 >100% 缩放的
            # 显示器上对窗口做位图拉伸，布局右缘会被裁掉
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (OSError, AttributeError):
        pass

    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QApplication
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    from PyQt5.QtGui import QIcon

    from .ui import MainWindow
    from .util import resource_path

    app = QApplication(sys.argv[:1])
    app.setApplicationName("DownloadsTool")
    app.setStyle("Fusion")
    icon = QIcon(resource_path("icon.ico"))
    if icon.isNull():
        icon = QIcon(resource_path("icon.png"))
    app.setWindowIcon(icon)
    win = MainWindow()
    win.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
