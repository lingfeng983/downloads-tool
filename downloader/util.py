"""工具函数：格式化与文件操作（对应原 FormatUtils / FileUtils）"""
import os
import shutil
import sys
import threading
import time


def resource_path(name: str) -> str:
    """随程序分发的资源文件路径（兼容源码运行与 PyInstaller 单文件）"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, "assets", name)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "assets", name)


def format_size(size: int | float | None) -> str:
    if size is None or size < 0:
        return "未知"
    if size < 1024:
        return f"{int(size)} B"
    if size < 1024**2:
        return f"{size / 1024:.2f} KB"
    if size < 1024**3:
        return f"{size / 1024**2:.2f} MB"
    return f"{size / 1024**3:.2f} GB"


def format_speed(bytes_per_sec: float) -> str:
    if bytes_per_sec <= 0:
        return "0 B/s"
    return format_size(bytes_per_sec) + "/s"


def format_progress(ratio: float) -> str:
    return f"{ratio * 100:.1f}%"


def format_remaining(remaining_bytes: int, speed: float) -> str:
    """按当前速度估算剩余时间。UI 目前未展示，保留供后续启用剩余时间列。"""
    if speed <= 0:
        return "计算中..."
    seconds = int(remaining_bytes / speed)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}小时{m}分钟"
    if m > 0:
        return f"{m}分钟{s}秒"
    return f"{s}秒"


def path_key(path: str) -> str:
    """跨线程比较文件路径用的归一化键（Windows 不区分大小写）"""
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _path_taken(path: str) -> bool:
    """成品文件、下载中 .parts 目录或合并临时文件任一存在都视为被占用"""
    return (os.path.exists(path)
            or os.path.exists(parts_dir(path))
            or os.path.exists(path + ".merging"))


def unique_path(directory: str, filename: str, is_taken=None) -> str:
    """为文件挑选未被占用的目标路径，冲突时追加 (1)(2)...。

    除最终成品外，还检查残留 .parts / .merging；is_taken(path) 用于叠加
    管理器内存中其它在途任务的占用检查。
    """
    stem, ext = os.path.splitext(filename)
    i = 0
    while True:
        candidate = os.path.join(
            directory, filename if i == 0 else f"{stem}({i}){ext}")
        taken = _path_taken(candidate) or (is_taken(candidate) if is_taken else False)
        if not taken:
            return candidate
        i += 1


def has_enough_space(directory: str, required_bytes: int) -> bool:
    check = directory
    while check and not os.path.isdir(check):
        check = os.path.dirname(check)
    if not check:
        return False
    return shutil.disk_usage(check).free > required_bytes


def parts_dir(target_path: str) -> str:
    return target_path + ".parts"


def remove_dir(path: str):
    shutil.rmtree(path, ignore_errors=True)


class SpeedLimiter:
    """线程安全的令牌桶限速：每秒连续补充 rate 字节，rate<=0 表示不限速。
    支持部分授予，避免"整秒窗口+整块配额"造成多线程互相饿死、
    速度呈停顿/突发脉冲（进而导致剩余时间显示不出来）。"""

    def __init__(self, rate: float = 0):
        self.rate = rate
        self._lock = threading.Lock()
        self._tokens = rate
        self._last = time.monotonic()

    def set_rate(self, rate: float):
        with self._lock:
            self.rate = rate
            self._tokens = max(rate, 0)
            self._last = time.monotonic()

    def consume(self, nbytes: int | float):
        remaining = float(nbytes)
        while remaining > 0:
            with self._lock:
                if self.rate <= 0:
                    return
                now = time.monotonic()
                self._tokens = min(self.rate,
                                   self._tokens + (now - self._last) * self.rate)
                self._last = now
                take: float = min(remaining, self._tokens)
                if take > 0:
                    self._tokens -= take
                    remaining -= take
                    continue
                sleep_for = remaining / self.rate
            time.sleep(min(max(sleep_for, 0.005), 0.1))
